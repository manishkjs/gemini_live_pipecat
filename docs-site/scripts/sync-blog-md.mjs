#!/usr/bin/env node
/**
 * Generates public/blog/we-blamed-the-llm-it-was-the-plumbing.md directly from its MDX source
 * so coding agents get a clean, drift-free Markdown mirror on every build.
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, '..');
const slug = 'we-blamed-the-llm-it-was-the-plumbing';
const srcPath = path.join(root, 'src', 'content', 'docs', 'blog', `${slug}.mdx`);
const scorecardPath = path.join(root, 'src', 'components', 'blog', 'BlogScorecardList.astro');
const outDir = path.join(root, 'public', 'blog');
const outPath = path.join(outDir, `${slug}.md`);
const checkOnly = process.argv.includes('--check');

function extractScorecardTable() {
  const src = fs.readFileSync(scorecardPath, 'utf8');
  const rowRe =
    /\{\s*label:\s*'([^']+)',\s*before:\s*'([^']+)',\s*after:\s*'([^']+)',\s*gain:\s*'([^']+)'\s*\}/g;
  const lines = [
    '| Layer | Before | After | Result |',
    '|---|---|---|---|',
  ];
  let match;
  while ((match = rowRe.exec(src)) !== null) {
    lines.push(`| ${match[1]} | ${match[2]} | ${match[3]} | ${match[4]} |`);
  }
  if (lines.length === 2) {
    throw new Error('[sync-blog] Failed to parse scorecard rows from BlogScorecardList.astro');
  }
  return lines.join('\n');
}

function mdxToPlainMarkdown(raw) {
  const scorecardTable = extractScorecardTable();
  let body = raw.replace(/^---[\s\S]*?---\n+/, '');
  body = body.replace(/^import\s+.*;\s*$/gm, '');
  body = body.replace(/<div class="gl-blog-article">\s*/g, '');
  body = body.replace(/<\/div>\s*$/g, '');
  body = body.replace(/<div class="not-content gl-blog-meta">[\s\S]*?<\/div>\s*/g, '');
  body = body.replace(
    /<p class="gl-blog-deck">\s*([\s\S]*?)\s*<\/p>/g,
    (_, text) => `> ${text.trim().replace(/&ldquo;|&rdquo;/g, '"')}\n`,
  );
  body = body.replace(
    /<BlogUnderHood\s+label="([^"]+)">([\s\S]*?)<\/BlogUnderHood>/g,
    (_, label, inner) => {
      const cleaned = inner
        .replace(/<\/?ul>/g, '')
        .replace(/^[ \t]*<li>([\s\S]*?)<\/li>[ \t]*$/gm, (_, li) => `- ${li.trim()}`)
        .replace(/<p>([\s\S]*?)<\/p>/g, '$1')
        .replace(/<code>([\s\S]*?)<\/code>/g, '`$1`')
        .replace(/&lt;/g, '<')
        .replace(/&gt;/g, '>')
        .replace(/&amp;/g, '&')
        .split('\n')
        .map((line) => line.trim())
        .filter((line) => line.length > 0)
        .join('\n');
      return `**${label}:**\n\n${cleaned}`;
    },
  );
  body = body.replace(/^<BlogScorecardList\s*\/>\s*$/gm, `${scorecardTable}\n\n`);
  body = body.replace(/^<[A-Z][A-Za-z0-9]*[^>]*\/>\s*$/gm, '');
  body = body.replace(/\n{3,}/g, '\n\n').trim();

  const header = [
    '# We Blamed the LLM. It Was the Plumbing.',
    '',
    '> Published in the Gemini Live Engineering Blog (December 2026). Full index: [llms.txt](/gemini-live/llms.txt)',
    '',
  ].join('\n');

  return header + body + '\n';
}

const expected = mdxToPlainMarkdown(fs.readFileSync(srcPath, 'utf8'));

if (checkOnly) {
  const actual = fs.existsSync(outPath) ? fs.readFileSync(outPath, 'utf8') : '';
  if (actual !== expected) {
    console.error('[sync-blog] ERROR: public/blog .md mirror drifted from MDX. Run "npm run sync-blog".');
    process.exit(1);
  }
  console.log('[sync-blog] OK: public/blog markdown mirror matches MDX.');
} else {
  fs.mkdirSync(outDir, { recursive: true });
  fs.writeFileSync(outPath, expected, 'utf8');
  console.log('[sync-blog] Synced public/blog markdown mirror from MDX.');
}
