#!/usr/bin/env node
/**
 * Generates a lightweight static redirect site in `docs-site/dist/` forwarding
 * every legacy `https://manishkjs.github.io/gemini_live_pipecat/*` URL to the
 * single canonical docs site at `https://manishkjs.github.io/gemini-live/*`.
 *
 * Zero external CSS, zero npm dependencies, zero duplicate documentation copy.
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const CANONICAL_ORIGIN = 'https://manishkjs.github.io';
export const OLD_PREFIX = '/gemini_live_pipecat';
export const NEW_PREFIX = '/gemini-live';
export const CANONICAL_ROOT = `${CANONICAL_ORIGIN}${NEW_PREFIX}/`;

export const SUBSTACK_ROOT = 'https://manishkjs.substack.com/';

/**
 * Legacy routes that moved off GitHub Pages to external destinations (Substack).
 */
export const EXTERNAL_REDIRECTS = {
  'blog/': SUBSTACK_ROOT,
  'blog/we-blamed-the-llm-it-was-the-plumbing/':
    'https://manishkjs.substack.com/p/we-blamed-the-llm-it-was-the-plumbing',
};

export const LEGACY_ROUTES = [
  '',
  'architecture/',
  'audio-engineering/',
  'audio-engineering/noise-and-vad/',
  'blog/',
  'blog/we-blamed-the-llm-it-was-the-plumbing/',
  'deployment/',
  'evaluation/',
  'executive-overview/',
  'frameworks/',
  'gemini-live-configuration/',
  'gemini-live-skill/',
  'getting-started/',
  'latency-and-telemetry/',
  'optimization/',
  'optimization/cached-tts/',
  'optimization/history-pruning/',
  'optimization/prompt-cards/',
  'optimization/sliding-window/',
  'pricing/',
  'pricing-calculator/',
  'prompt-engineering/',
  'prompt-optimization/',
  'tools/',
  'troubleshooting/',
  'voice-playground/',
];

/**
 * Rewrites a legacy `/gemini_live_pipecat/...` pathname, query, and hash to the
 * canonical `https://manishkjs.github.io/gemini-live/...` URL while blocking
 * protocol-relative or open-redirect paths.
 *
 * @param {string} pathname
 * @param {string} [search]
 * @param {string} [hash]
 * @returns {string}
 */
export function buildCanonicalTarget(pathname, search = '', hash = '') {
  const raw = String(pathname ?? '');
  let suffix = raw;
  if (suffix === OLD_PREFIX || suffix === `${OLD_PREFIX}/`) {
    suffix = '/';
  } else if (suffix.startsWith(`${OLD_PREFIX}/`)) {
    suffix = suffix.slice(OLD_PREFIX.length);
  }
  const safeSuffix = suffix.replace(/^\/+/, '');
  const cleanSearch = search && search.startsWith('?') ? search : '';
  const cleanHash = hash && hash.startsWith('#') ? hash : '';
  return `${CANONICAL_ROOT}${safeSuffix}${cleanSearch}${cleanHash}`;
}

/**
 * Escapes HTML attribute special characters.
 * @param {string} value
 * @returns {string}
 */
function escapeAttr(value) {
  return value
    .replaceAll('&', '&amp;')
    .replaceAll('"', '&quot;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;');
}

/**
 * Renders a self-contained static redirect HTML document with `<link rel="canonical">`,
 * `<meta http-equiv="refresh">`, and instant `window.location.replace(...)`.
 *
 * @param {{ route?: string; isCatchAll?: boolean }} [options]
 * @returns {string}
 */
export function renderRedirectHtml({ route = '', targetUrl, isCatchAll = false } = {}) {
  const cleanRoute = route.replace(/^\/+/, '');
  const fallbackTarget = targetUrl ?? EXTERNAL_REDIRECTS[cleanRoute] ?? `${CANONICAL_ROOT}${cleanRoute}`;
  const escaped = escapeAttr(fallbackTarget);
  const inlineScript = isCatchAll
    ? `(() => {
        const oldPrefix = ${JSON.stringify(OLD_PREFIX)};
        const canonicalRoot = ${JSON.stringify(CANONICAL_ROOT)};
        const p = window.location.pathname || '';
        const suffix = p === oldPrefix || p === oldPrefix + '/' ? '' :
          (p.startsWith(oldPrefix + '/') ? p.slice(oldPrefix.length + 1) : p.replace(/^\\/+/, ''));
        const target = canonicalRoot + suffix.replace(/^\\/+/, '') + (window.location.search || '') + (window.location.hash || '');
        window.location.replace(target);
      })();`
    : `(() => {
        const target = ${JSON.stringify(fallbackTarget)} + (window.location.search || '') + (window.location.hash || '');
        window.location.replace(target);
      })();`;

  return `<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <meta name="robots" content="noindex" />
    <title>Moved to Gemini Live Docs</title>
    <link rel="canonical" href="${escaped}" />
    <meta http-equiv="refresh" content="0; url=${escaped}" />
    <script>${inlineScript}</script>
    <style>
      body { font-family: system-ui, -apple-system, sans-serif; color: #111827; max-width: 36rem; margin: 4rem auto; padding: 0 1.25rem; line-height: 1.6; }
      a { color: #2563eb; text-decoration: none; font-weight: 500; }
      a:hover { text-decoration: underline; }
    </style>
  </head>
  <body>
    <p>This documentation has moved to <a href="${escaped}">${escaped}</a>.</p>
  </body>
</html>
`;
}

/**
 * Writes the static redirect site into `distDir`.
 * @param {string} distDir
 * @returns {{ filesWritten: number }}
 */
export function buildRedirectSite(distDir) {
  fs.rmSync(distDir, { recursive: true, force: true });
  fs.mkdirSync(distDir, { recursive: true });

  let filesWritten = 0;
  for (const route of LEGACY_ROUTES) {
    const outFile = route ? path.join(distDir, route, 'index.html') : path.join(distDir, 'index.html');
    fs.mkdirSync(path.dirname(outFile), { recursive: true });
    fs.writeFileSync(outFile, renderRedirectHtml({ route }), 'utf8');
    filesWritten += 1;
  }

  fs.writeFileSync(
    path.join(distDir, '404.html'),
    renderRedirectHtml({ route: '', isCatchAll: true }),
    'utf8',
  );
  filesWritten += 1;

  // Prevent GitHub Pages Jekyll processing so filenames are served verbatim.
  fs.writeFileSync(path.join(distDir, '.nojekyll'), '', 'utf8');
  filesWritten += 1;

  return { filesWritten };
}

const isDirectRun =
  process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isDirectRun) {
  const __dirname = path.dirname(fileURLToPath(import.meta.url));
  const distDir = path.join(__dirname, 'dist');
  const { filesWritten } = buildRedirectSite(distDir);
  console.log(
    `[build-redirect] OK: generated ${filesWritten} redirect files in ${distDir} -> ${CANONICAL_ROOT}`,
  );
}
