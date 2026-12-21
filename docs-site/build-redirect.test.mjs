import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { describe, it } from 'node:test';
import {
  CANONICAL_ROOT,
  LEGACY_ROUTES,
  buildCanonicalTarget,
  buildRedirectSite,
  renderRedirectHtml,
} from './build-redirect.mjs';

describe('buildCanonicalTarget', () => {
  it('rewrites legacy /gemini_live_pipecat paths to /gemini-live preserving query and hash', () => {
    assert.equal(
      buildCanonicalTarget('/gemini_live_pipecat/'),
      'https://manishkjs.github.io/gemini-live/',
    );
    assert.equal(
      buildCanonicalTarget('/gemini_live_pipecat/optimization/', '?tab=1', '#choose-a-pillar'),
      'https://manishkjs.github.io/gemini-live/optimization/?tab=1#choose-a-pillar',
    );
    assert.equal(
      buildCanonicalTarget('/gemini_live_pipecat/SKILL.md'),
      'https://manishkjs.github.io/gemini-live/SKILL.md',
    );
  });

  it('prevents open redirects on leading double slashes', () => {
    const target = buildCanonicalTarget('/gemini_live_pipecat///evil.example/phish');
    assert.equal(target.startsWith(CANONICAL_ROOT), true);
    assert.equal(target, 'https://manishkjs.github.io/gemini-live/evil.example/phish');
  });
});

describe('buildRedirectSite', () => {
  it('writes canonical redirect pages for every legacy route plus 404 catch-all with zero external CSS', () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'gemini-live-redirect-test-'));
    try {
      const { filesWritten } = buildRedirectSite(tmpDir);
      assert.equal(filesWritten, LEGACY_ROUTES.length + 2);

      const optHtml = fs.readFileSync(path.join(tmpDir, 'optimization', 'index.html'), 'utf8');
      assert.ok(
        optHtml.includes('href="https://manishkjs.github.io/gemini-live/optimization/"'),
        'Expected canonical optimization URL',
      );
      const blogPostHtml = fs.readFileSync(
        path.join(tmpDir, 'blog', 'we-blamed-the-llm-it-was-the-plumbing', 'index.html'),
        'utf8',
      );
      assert.ok(
        blogPostHtml.includes('url=https://manishkjs.substack.com/p/we-blamed-the-llm-it-was-the-plumbing'),
        'Expected legacy blog post to redirect directly to Substack',
      );
      assert.ok(
        optHtml.includes('content="0; url=https://manishkjs.github.io/gemini-live/optimization/"'),
        'Expected meta refresh redirect',
      );
      assert.equal(
        /<link[^>]+rel=["']stylesheet["']/i.test(optHtml),
        false,
        'Redirect stub must not depend on external CSS files',
      );

      const notFoundHtml = fs.readFileSync(path.join(tmpDir, '404.html'), 'utf8');
      assert.ok(notFoundHtml.includes('window.location.replace(target)'));
      assert.equal(fs.existsSync(path.join(tmpDir, '.nojekyll')), true);
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it('escapes HTML attribute characters cleanly', () => {
    const html = renderRedirectHtml({ route: 'foo/"bar">' });
    assert.equal(html.includes('&quot;'), true);
    assert.equal(html.includes('&gt;'), true);
  });
});
