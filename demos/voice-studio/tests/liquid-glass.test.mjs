import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

import { DEFAULT_SETTINGS } from "../src/lib/voice-session.ts";
import { PERSONAS } from "../src/lib/personas.ts";

let viteServer;

test.before(async () => {
  viteServer = await createServer({
    root: new URL("..", import.meta.url).pathname,
    server: { middlewareMode: true },
    appType: "custom",
    logLevel: "silent",
  });
});

test.after(async () => {
  await viteServer?.close();
});

test("Liquid Glass primitives render dark-ready glass hosts, styles, tabs, button groups, and inputs", async () => {
  const lg = await viteServer.ssrLoadModule("/src/components/liquid-glass/index.ts");
  const { GlassInput } = await viteServer.ssrLoadModule("/src/components/liquid-glass/glass-input.tsx");

  const stylesHtml = renderToStaticMarkup(React.createElement(lg.GlassStyles));
  assert.match(stylesHtml, /\[data-glass-host\]/);
  assert.match(stylesHtml, /\[data-glass-ready\]/);

  const cardHtml = renderToStaticMarkup(
    React.createElement(
      lg.GlassCard,
      { blur: 14, className: "rounded-[20px]" },
      React.createElement("span", null, "Obsidian glass body"),
    ),
  );
  assert.match(cardHtml, /data-glass-host/);
  assert.match(cardHtml, /Obsidian glass body/);

  const buttonHtml = renderToStaticMarkup(
    React.createElement(
      lg.GlassButton,
      { material: "tinted", className: "bg-[#38bdf8] text-[#05121d]" },
      "Start Voice Session",
    ),
  );
  assert.match(buttonHtml, /data-glass-host/);
  assert.match(buttonHtml, /Start Voice Session/);

  const tabsHtml = renderToStaticMarkup(
    React.createElement(lg.GlassTabs, {
      "aria-label": "Voice engine",
      value: "live",
      onValueChange: () => {},
      options: [
        { value: "live", label: "Gemini Live" },
        { value: "cascade", label: "Cascade STT · TTS" },
      ],
    }),
  );
  assert.match(tabsHtml, /Voice engine/);
  assert.match(tabsHtml, /Gemini Live/);
  assert.match(tabsHtml, /Cascade STT · TTS/);

  const groupHtml = renderToStaticMarkup(
    React.createElement(
      lg.GlassButtonGroup,
      { material: "clear", "aria-label": "Call controls" },
      React.createElement(lg.GlassButtonGroupItem, { id: "btn-mic" }, "Mic"),
      React.createElement(lg.GlassButtonGroupSeparator),
      React.createElement(lg.GlassButtonGroupItem, { id: "btn-spk" }, "Speaker"),
    ),
  );
  assert.match(groupHtml, /id="btn-mic"/);
  assert.match(groupHtml, /id="btn-spk"/);

  const inputHtml = renderToStaticMarkup(
    React.createElement(GlassInput, {
      id: "vobiz-phone-input",
      value: "+91 98765 43210",
      onValueChange: () => {},
    }),
  );
  assert.match(inputHtml, /id="vobiz-phone-input"/);
  assert.match(inputHtml, /data-glass-host/);
});

test("AmbientBackdrop and NoiseLaneScope stage render real DOM orbs and GlassCard wrapper", async () => {
  const { default: AmbientBackdrop } = await viteServer.ssrLoadModule(
    "/src/components/studio/ambient-backdrop.tsx",
  );
  const { default: NoiseLaneScope } = await viteServer.ssrLoadModule(
    "/src/components/studio/noise-lane-scope.tsx",
  );

  const backdropHtml = renderToStaticMarkup(
    React.createElement(AmbientBackdrop, { personaAccent: "#38bdf8", isLiveCall: false }),
  );
  assert.match(backdropHtml, /ambient-orb--persona/);
  assert.match(backdropHtml, /ambient-arcs/);

  const emptySnap = {
    seq: 0,
    noiseLane: "split",
    denoiser: "dpdfnet",
    active: true,
    overcap: false,
    breakerOpen: false,
    rmsDropDb: 12,
    rawOnlyStarts: 2,
    samples: [],
    lastBatch: [],
    lastReceivedAt: 0,
  };
  const scopeHtml = renderToStaticMarkup(
    React.createElement(NoiseLaneScope, {
      variant: "stage",
      noiseLane: "split",
      active: true,
      muted: false,
      noiseLaneStatus: null,
      subscribeNoiseLaneRms: () => () => {},
      getNoiseLaneRmsSnapshot: () => emptySnap,
    }),
  );
  assert.match(scopeHtml, /data-testid="noise-lane-scope-stage"/);
  assert.match(scopeHtml, /data-glass-host/);
  assert.match(scopeHtml, /Voice lane/);
  assert.match(scopeHtml, /Noise filtered/);
});

test("VobizCallDialog renders Liquid Glass modal when open and nothing when closed", async () => {
  const { default: VobizCallDialog } = await viteServer.ssrLoadModule(
    "/src/components/studio/vobiz-call-dialog.tsx",
  );
  const persona = PERSONAS[0];
  const mockStudio = {
    persona,
    settings: { ...DEFAULT_SETTINGS, personaId: persona.id },
  };

  const closedHtml = renderToStaticMarkup(
    React.createElement(VobizCallDialog, {
      open: false,
      onClose: () => {},
      studio: mockStudio,
    }),
  );
  assert.equal(closedHtml, "");

  const openHtml = renderToStaticMarkup(
    React.createElement(VobizCallDialog, {
      open: true,
      onClose: () => {},
      studio: mockStudio,
    }),
  );
  assert.match(openHtml, /id="vobiz-call-dialog"/);
  assert.match(openHtml, /role="dialog"/);
  assert.match(openHtml, /Call My Phone/);
  assert.match(openHtml, /Gemini Live/);
  assert.match(openHtml, /Split-Lane Audio/);
  assert.match(openHtml, /data-glass-host/);
});

test("Observability telemetry polling stays gated pre-call until a diagnostic token is minted", async () => {
  const { createDiagnosticAccess, hasDiagnosticAccess } = await viteServer.ssrLoadModule(
    "/src/lib/session-diagnostics.ts",
  );
  const { shouldPollSessionTelemetry } = await viteServer.ssrLoadModule(
    "/src/components/observability-drawer.tsx",
  );

  const preCallSessionId = "s_precall_unminted_test";
  assert.equal(hasDiagnosticAccess(preCallSessionId), false);
  assert.equal(shouldPollSessionTelemetry(true, preCallSessionId), false);
  assert.equal(shouldPollSessionTelemetry(false, preCallSessionId), false);

  createDiagnosticAccess(preCallSessionId);
  assert.equal(hasDiagnosticAccess(preCallSessionId), true);
  assert.equal(shouldPollSessionTelemetry(true, preCallSessionId), true);
  assert.equal(shouldPollSessionTelemetry(false, preCallSessionId), false);
});

test("Frosted CSS rules place -webkit-backdrop-filter before standard backdrop-filter for LightningCSS", async () => {
  const { readFileSync } = await import("node:fs");
  const root = new URL("..", import.meta.url);
  for (const rel of ["src/components/liquid-glass-theme.css", "src/components/voice-studio.css"]) {
    const css = readFileSync(new URL(rel, root), "utf8");
    const badOrder = /^[ \t]*backdrop-filter:[^\n]+\n[ \t]*-webkit-backdrop-filter:/m;
    assert.equal(
      badOrder.test(css),
      false,
      `${rel} must declare -webkit-backdrop-filter before standard backdrop-filter`,
    );
  }
});
