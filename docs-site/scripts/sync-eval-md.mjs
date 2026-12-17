#!/usr/bin/env node
/**
 * Generates public/evaluation.md directly from src/content/docs/evaluation.mdx
 * so the agent-readable Markdown mirror never drifts from the rendered page.
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, '..');
const srcPath = path.join(root, 'src', 'content', 'docs', 'evaluation.mdx');
const outPath = path.join(root, 'public', 'evaluation.md');
const checkOnly = process.argv.includes('--check');

function mdxToPlainMarkdown(raw) {
  let body = raw.replace(/^---[\s\S]*?---\n+/, '');
  // Drop ESM imports
  body = body.replace(/^import\s+.*;\s*$/gm, '');
  // Extract CopyPromptCard prompt text
  body = body.replace(
    /<CopyPromptCard[\s\S]*?title="([^"]+)"[\s\S]*?prompt=\{`([\s\S]*?)`\}\s*\/>/g,
    (_, title, prompt) => `**${title}:**\n\n\`\`\`text\n${prompt.trim()}\n\`\`\``,
  );
  // Extract OneMinute fields into plain bullet list.
  body = body.replace(/<OneMinute([\s\S]*?)\/>/g, (_, attrs) => {
    const readAttr = (key) => {
      const escapedKey = key.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const match = attrs.match(new RegExp(`${escapedKey}="([^"]+)"`));
      return match?.[1] ?? '';
    };
    return [
      '> **In one minute**',
      `> - **Covers:** ${readAttr('what')}`,
      `> - **Why it matters:** ${readAttr('why')}`,
      `> - **Key number:** ${readAttr('number')}`,
      `> - **Decision:** ${readAttr('decide')}`,
    ].join('\n');
  });
  // Drop purely visual Astro component self-closing tags
  body = body.replace(/^<[A-Z][A-Za-z0-9]*[^>]*\/>\s*$/gm, '');
  body = body.replace(/\n{3,}/g, '\n\n').trim();

  const header = [
    '# Evaluating Gemini Live',
    '',
    '> For the complete documentation index, see [llms.txt](/gemini-live/llms.txt) and [SKILL.md](/gemini-live/SKILL.md).',
    '',
  ].join('\n');

  return header + body + '\n';
}

const expected = mdxToPlainMarkdown(fs.readFileSync(srcPath, 'utf8'));

if (checkOnly) {
  const actual = fs.existsSync(outPath) ? fs.readFileSync(outPath, 'utf8') : '';
  if (actual !== expected) {
    console.error('[sync-eval] ERROR: public/evaluation.md drifted from evaluation.mdx. Run "npm run sync-eval".');
    process.exit(1);
  }
  console.log('[sync-eval] OK: public/evaluation.md matches evaluation.mdx.');
} else {
  fs.writeFileSync(outPath, expected, 'utf8');
  console.log('[sync-eval] Synced public/evaluation.md from evaluation.mdx.');
}
