import assert from "node:assert/strict";
import test from "node:test";

import {
  DEFAULT_VOBIZ_SIGNUP_URL,
  buildVobizCallUrl,
  buildVobizSessionUrl,
  buildVobizStatusUrl,
  formatIndianPhoneDisplay,
  formatVobizStatusLabel,
  isTerminalVobizStatus,
  mapNoiseLaneToVobiz,
  normalizeIndianPhoneInput,
  parseVobizCallSession,
  parseVobizStatus,
  vobizNoiseLaneLabel,
} from "../src/lib/vobiz-telephony.ts";

test("normalizeIndianPhoneInput normalizes 10-digit, 0-prefixed, 91-prefixed, and spaced +91 numbers", () => {
  const tenDigit = normalizeIndianPhoneInput("9876543210");
  assert.equal(tenDigit.valid, true);
  assert.equal(tenDigit.normalized, "+919876543210");
  assert.equal(tenDigit.display, "+91 98765 43210");
  assert.equal(tenDigit.error, null);

  const zeroPrefixed = normalizeIndianPhoneInput("098765 43210");
  assert.equal(zeroPrefixed.valid, true);
  assert.equal(zeroPrefixed.normalized, "+919876543210");

  const ninetyOnePrefixed = normalizeIndianPhoneInput("91-98765-43210");
  assert.equal(ninetyOnePrefixed.valid, true);
  assert.equal(ninetyOnePrefixed.normalized, "+919876543210");

  const fullFormatted = normalizeIndianPhoneInput("+91 98765 43210");
  assert.equal(fullFormatted.valid, true);
  assert.equal(fullFormatted.normalized, "+919876543210");
  assert.equal(fullFormatted.display, "+91 98765 43210");

  const international = normalizeIndianPhoneInput("+1 (415) 555-0199");
  assert.equal(international.valid, true);
  assert.equal(international.normalized, "+14155550199");
});

test("normalizeIndianPhoneInput rejects empty, short, and malformed phone numbers", () => {
  assert.equal(normalizeIndianPhoneInput("").valid, false);
  assert.equal(normalizeIndianPhoneInput("   ").valid, false);
  assert.equal(normalizeIndianPhoneInput("12345").valid, false);
  assert.equal(normalizeIndianPhoneInput("5123456789").valid, false); // Indian mobiles start with 6-9
  assert.equal(normalizeIndianPhoneInput("+0123456789").valid, false);
  assert.equal(normalizeIndianPhoneInput("not-a-phone").valid, false);
});

test("formatIndianPhoneDisplay formats +91 numbers and leaves others intact", () => {
  assert.equal(formatIndianPhoneDisplay("+919876543210"), "+91 98765 43210");
  assert.equal(formatIndianPhoneDisplay("+14155550199"), "+14155550199");
});

test("mapNoiseLaneToVobiz maps studio noise lanes to Vobiz API contract values", () => {
  assert.equal(mapNoiseLaneToVobiz("split"), "split_lane");
  assert.equal(mapNoiseLaneToVobiz("inline"), "single_denoised");
  assert.equal(mapNoiseLaneToVobiz("off"), "raw");

  assert.equal(vobizNoiseLaneLabel("split_lane"), "Split-Lane Audio");
  assert.equal(vobizNoiseLaneLabel("single_denoised"), "Single Denoised");
  assert.equal(vobizNoiseLaneLabel("raw"), "Raw Mic");
});

test("Vobiz URL builders preserve subpaths and reject unsafe protocols", () => {
  assert.equal(
    buildVobizStatusUrl("https://voice.example.com"),
    "https://voice.example.com/api/telephony/vobiz/status",
  );
  assert.equal(
    buildVobizCallUrl("https://voice.example.com/demo/"),
    "https://voice.example.com/demo/api/telephony/vobiz/call",
  );
  assert.equal(
    buildVobizSessionUrl("sess-42/abc", "https://voice.example.com"),
    "https://voice.example.com/api/telephony/vobiz/calls/sess-42%2Fabc",
  );
  assert.throws(() => buildVobizStatusUrl("javascript:alert(1)"));
  assert.throws(() => buildVobizSessionUrl("   ", "https://voice.example.com"));
});

test("parseVobizStatus handles ready and setup-required payloads cleanly", () => {
  assert.equal(parseVobizStatus(null), null);
  assert.equal(parseVobizStatus([]), null);

  const missingStatus = parseVobizStatus({
    configured: false,
    ready_for_outbound: false,
    from_number: "",
    public_base_url: "",
    missing: ["VOBIZ_AUTH_ID", "VOBIZ_AUTH_TOKEN", "VOBIZ_FROM_NUMBER", "VOBIZ_PUBLIC_BASE_URL"],
    active_calls: 0,
    signup_url: "javascript:bad()",
  });
  assert.ok(missingStatus);
  assert.equal(missingStatus.ready_for_outbound, false);
  assert.deepEqual(missingStatus.missing, [
    "VOBIZ_AUTH_ID",
    "VOBIZ_AUTH_TOKEN",
    "VOBIZ_FROM_NUMBER",
    "VOBIZ_PUBLIC_BASE_URL",
  ]);
  assert.equal(missingStatus.signup_url, DEFAULT_VOBIZ_SIGNUP_URL);

  const readyStatus = parseVobizStatus({
    configured: true,
    ready_for_outbound: true,
    dial_pin_required: true,
    allowed_prefixes: ["+91"],
    max_concurrent_calls: 3,
    from_number: "+918045681234",
    public_base_url: "https://voice.example.com",
    missing: [],
    audio_format: {
      inbound: "audio/x-l16;rate=16000",
      outbound: "audio/x-l16;rate=24000",
      fallback: "audio/x-mulaw;rate=8000",
    },
    active_calls: 2,
    signup_url: "https://console.vobiz.ai/",
  });
  assert.ok(readyStatus);
  assert.equal(readyStatus.dial_pin_required, true);
  assert.deepEqual(readyStatus.allowed_prefixes, ["+91"]);
  assert.equal(readyStatus.max_concurrent_calls, 3);
  assert.ok(readyStatus);
  assert.equal(readyStatus.ready_for_outbound, true);
  assert.equal(readyStatus.from_number, "+918045681234");
  assert.equal(readyStatus.active_calls, 2);
});

test("parseVobizCallSession and status lifecycle helpers track Ringing -> Connected -> Ended", () => {
  assert.equal(parseVobizCallSession(null), null);
  assert.equal(parseVobizCallSession({}), null);

  const sess = parseVobizCallSession({
    session_id: "vobiz_abc123",
    call_uuid: "uuid-999",
    status: "ringing",
    to: "+919876543210",
    from: "+918045681234",
    persona: "axis-bank",
    engine: "live",
    noise_lane: "split_lane",
  });
  assert.ok(sess);
  assert.equal(sess.session_id, "vobiz_abc123");
  assert.equal(sess.status, "ringing");
  assert.equal(isTerminalVobizStatus(sess.status), false);
  assert.equal(formatVobizStatusLabel("ringing"), "Ringing");
  assert.equal(formatVobizStatusLabel("connected"), "Connected");
  assert.equal(formatVobizStatusLabel("ended"), "Ended");
  assert.equal(isTerminalVobizStatus("connected"), false);
  assert.equal(isTerminalVobizStatus("ended"), true);
  assert.equal(isTerminalVobizStatus("failed"), true);
});
