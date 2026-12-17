import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { describe, it } from 'node:test';
import {
  normalizeBase,
  parseGitHubRepoFromGitConfig,
  resolveSiteBase,
} from '../scripts/base-path.mjs';
import { verifyDist } from '../scripts/verify-dist.mjs';

/**
 * Creates a minimal valid built Astro `dist/` directory in a temp folder.
 * @param {string} base
 */
function createValidFixture(base) {
  const distDir = fs.mkdtempSync(path.join(os.tmpdir(), 'gemini-live-dist-test-'));
  const prefix = base === '/' ? '' : base;
  const cssContent = [
    ':root { --gl-card-border: #e5e7eb; --gl-text-primary: #111827; }',
    `@font-face { font-family: Inter; src: url("${prefix}/_astro/inter.woff2") format("woff2"); }`,
    'body { font-family: Inter, sans-serif; color: var(--gl-text-primary); }',
    '/* padding */'.repeat(1000),
  ].join('\n');

  fs.mkdirSync(path.join(distDir, '_astro'), { recursive: true });
  fs.mkdirSync(path.join(distDir, 'optimization'), { recursive: true });
  fs.mkdirSync(path.join(distDir, 'audio', 'eval'), { recursive: true });

  fs.writeFileSync(path.join(distDir, '_astro', 'common.TESTHASH.css'), cssContent, 'utf8');
  fs.writeFileSync(path.join(distDir, '_astro', 'inter.woff2'), 'FAKE_WOFF2_BYTES', 'utf8');
  fs.writeFileSync(path.join(distDir, '_astro', 'page.TESTHASH.js'), 'console.log("ok");', 'utf8');
  fs.writeFileSync(path.join(distDir, 'audio', 'eval', 'clean.mp3'), 'FAKE_MP3', 'utf8');

  const pageHtml = `<!doctype html>
<html>
  <head>
    <link rel="stylesheet" href="${prefix}/_astro/common.TESTHASH.css">
    <script type="module" src="${prefix}/_astro/page.TESTHASH.js"></script>
  </head>
  <body>
    <button data-play-src="${prefix}/audio/eval/clean.mp3">Play</button>
  </body>
</html>`;

  fs.writeFileSync(path.join(distDir, 'index.html'), pageHtml, 'utf8');
  fs.writeFileSync(path.join(distDir, 'optimization', 'index.html'), pageHtml, 'utf8');
  return distDir;
}

describe('normalizeBase & resolveSiteBase', () => {
  it('normalizes slashes consistently', () => {
    assert.equal(normalizeBase('gemini-live/'), '/gemini-live');
    assert.equal(normalizeBase('/gemini_live_pipecat///'), '/gemini_live_pipecat');
    assert.equal(normalizeBase('/'), '/');
    assert.equal(normalizeBase(''), '/');
  });

  it('derives base automatically from GITHUB_REPOSITORY for project and user pages', () => {
    assert.equal(
      resolveSiteBase({ GITHUB_REPOSITORY: 'manishkjs/gemini-live' }),
      '/gemini-live',
    );
    assert.equal(
      resolveSiteBase({ GITHUB_REPOSITORY: 'manishkjs/gemini_live_pipecat' }),
      '/gemini_live_pipecat',
    );
    assert.equal(
      resolveSiteBase({ GITHUB_REPOSITORY: 'manishkjs/manishkjs.github.io' }),
      '/',
    );
  });

  it('gives DOCS_BASE precedence over GITHUB_REPOSITORY', () => {
    assert.equal(
      resolveSiteBase({
        DOCS_BASE: '/custom-prefix/',
        GITHUB_REPOSITORY: 'manishkjs/gemini-live',
      }),
      '/custom-prefix',
    );
  });

  it('auto-detects GitHub repository slug from .git/config HTTPS and SSH remotes', () => {
    const httpsConfig = '[remote "origin"]\n\turl = https://github.com/manishkjs/gemini_live_pipecat.git\n';
    const sshConfig = '[remote "origin"]\n\turl = git@github.com:manishkjs/gemini-live.git\n';
    assert.equal(parseGitHubRepoFromGitConfig(httpsConfig), 'manishkjs/gemini_live_pipecat');
    assert.equal(parseGitHubRepoFromGitConfig(sshConfig), 'manishkjs/gemini-live');
  });
});

describe('verifyDist regression suite', () => {
  it('passes on a valid self-contained build for /gemini_live_pipecat', () => {
    const distDir = createValidFixture('/gemini_live_pipecat');
    try {
      const res = verifyDist({
        distDir,
        base: '/gemini_live_pipecat',
        expectedBase: '/gemini_live_pipecat',
      });
      assert.equal(res.ok, true, res.errors.join('\n'));
      assert.equal(res.stats.htmlFiles, 2);
      assert.equal(res.stats.cssFiles, 1);
    } finally {
      fs.rmSync(distDir, { recursive: true, force: true });
    }
  });

  it('fails when base mismatches target repo and CSS points cross-repo (Sachin regression)', () => {
    const distDir = createValidFixture('/gemini-live');
    try {
      const res = verifyDist({
        distDir,
        base: '/gemini-live',
        expectedBase: '/gemini_live_pipecat',
      });
      assert.equal(res.ok, false);
      assert.ok(
        res.errors.some((e) => e.includes('Base path mismatch')),
        `Expected base mismatch error, got: ${res.errors.join('; ')}`,
      );

      // Even if someone passes base='/gemini_live_pipecat' while HTML still links /gemini-live/_astro/*.css:
      const crossRepoRes = verifyDist({
        distDir,
        base: '/gemini_live_pipecat',
        expectedBase: '/gemini_live_pipecat',
      });
      assert.equal(crossRepoRes.ok, false);
      assert.ok(
        crossRepoRes.errors.some((e) => e.includes('cross-repo asset link')),
        `Expected cross-repo asset error, got: ${crossRepoRes.errors.join('; ')}`,
      );
    } finally {
      fs.rmSync(distDir, { recursive: true, force: true });
    }
  });

  it('fails when an HTML page links a stale/missing hashed CSS file', () => {
    const distDir = createValidFixture('/gemini-live');
    try {
      const optPath = path.join(distDir, 'optimization', 'index.html');
      const broken = fs
        .readFileSync(optPath, 'utf8')
        .replace('common.TESTHASH.css', 'common.DAWMLuoP.css');
      fs.writeFileSync(optPath, broken, 'utf8');

      const res = verifyDist({ distDir, base: '/gemini-live' });
      assert.equal(res.ok, false);
      assert.ok(
        res.errors.some((e) => e.includes('missing stylesheet asset') && e.includes('DAWMLuoP')),
        `Expected missing stylesheet error, got: ${res.errors.join('; ')}`,
      );
    } finally {
      fs.rmSync(distDir, { recursive: true, force: true });
    }
  });

  it('fails when a non-404 HTML page has zero linked stylesheets', () => {
    const distDir = createValidFixture('/gemini-live');
    try {
      fs.writeFileSync(
        path.join(distDir, 'optimization', 'index.html'),
        '<!doctype html><html><body><h1>Unstyled</h1></body></html>',
        'utf8',
      );
      const res = verifyDist({ distDir, base: '/gemini-live' });
      assert.equal(res.ok, false);
      assert.ok(
        res.errors.some((e) => e.includes('missing <link rel="stylesheet">')),
        `Expected unstyled page error, got: ${res.errors.join('; ')}`,
      );
    } finally {
      fs.rmSync(distDir, { recursive: true, force: true });
    }
  });

  it('fails when a CSS bundle references a missing font file via url(...)', () => {
    const distDir = createValidFixture('/gemini-live');
    try {
      fs.unlinkSync(path.join(distDir, '_astro', 'inter.woff2'));
      const res = verifyDist({ distDir, base: '/gemini-live' });
      assert.equal(res.ok, false);
      assert.ok(
        res.errors.some((e) => e.includes('missing CSS url') && e.includes('inter.woff2')),
        `Expected missing font url error, got: ${res.errors.join('; ')}`,
      );
    } finally {
      fs.rmSync(distDir, { recursive: true, force: true });
    }
  });

  it('fails when custom.css design tokens are dropped from the bundle', () => {
    const distDir = createValidFixture('/gemini-live');
    try {
      fs.writeFileSync(
        path.join(distDir, '_astro', 'common.TESTHASH.css'),
        'body { margin: 0; }\n'.repeat(800),
        'utf8',
      );
      const res = verifyDist({ distDir, base: '/gemini-live' });
      assert.equal(res.ok, false);
      assert.ok(
        res.errors.some((e) => e.includes('missing required custom design token')),
        `Expected missing design token error, got: ${res.errors.join('; ')}`,
      );
    } finally {
      fs.rmSync(distDir, { recursive: true, force: true });
    }
  });

  it('fails when an audio clip data-play-src asset is missing', () => {
    const distDir = createValidFixture('/gemini-live');
    try {
      fs.unlinkSync(path.join(distDir, 'audio', 'eval', 'clean.mp3'));
      const res = verifyDist({ distDir, base: '/gemini-live' });
      assert.equal(res.ok, false);
      assert.ok(
        res.errors.some((e) => e.includes('missing audio-clip asset') && e.includes('clean.mp3')),
        `Expected missing audio asset error, got: ${res.errors.join('; ')}`,
      );
    } finally {
      fs.rmSync(distDir, { recursive: true, force: true });
    }
  });
});
