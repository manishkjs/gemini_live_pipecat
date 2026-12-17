#!/usr/bin/env node
/**
 * Build-output verifier for static Astro/Starlight GitHub Pages deployments.
 *
 * Fails fast before upload whenever:
 *   1. The configured `base` mismatches the target GitHub repository (`EXPECTED_BASE` / `GITHUB_REPOSITORY`).
 *   2. Any built HTML page links to a CSS, JS, image, video, track, or audio asset outside `base`
 *      (cross-repo asset hotlinking) or missing / 0-byte in `dist/`.
 *   3. Any non-404 HTML page lacks a valid linked stylesheet.
 *   4. Any CSS bundle in `dist/_astro/*.css` references a missing `url(...)` font/asset, or the
 *      site's custom design tokens (`--gl-card-border`, `--gl-text-primary`) are missing.
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { normalizeBase, resolveSiteBase } from './base-path.mjs';

const REQUIRED_CSS_TOKENS = ['--gl-card-border', '--gl-text-primary'];
const MIN_TOTAL_CSS_BYTES = 10_000;

/**
 * Recursively collects all file paths under `dir` matching `ext`.
 * @param {string} dir
 * @param {string} ext
 * @returns {string[]}
 */
function walkFiles(dir, ext) {
  const results = [];
  if (!fs.existsSync(dir)) {
    return results;
  }
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...walkFiles(full, ext));
    } else if (entry.isFile() && entry.name.endsWith(ext)) {
      results.push(full);
    }
  }
  return results;
}

/**
 * Checks whether a URL is external, protocol-relative, hash-only, or inline data.
 * @param {string} url
 * @returns {boolean}
 */
function isExternalOrInline(url) {
  return /^(https?:|mailto:|tel:|data:|blob:|javascript:|#|\/\/)/i.test(url);
}

/**
 * Maps a root-relative asset URL under `base` to a relative path inside `dist/`.
 * Returns `null` if the URL escapes `base` (for example, pointing cross-repo).
 * @param {string} rawUrl
 * @param {string} base
 * @returns {string | null}
 */
function mapAssetUrlToDistRel(rawUrl, base) {
  const clean = rawUrl.split('#', 1)[0].split('?', 1)[0];
  if (base === '/') {
    return clean.replace(/^\/+/, '');
  }
  const prefix = `${base}/`;
  if (!clean.startsWith(prefix)) {
    return null;
  }
  return clean.slice(prefix.length);
}

/**
 * Extracts local asset references from an HTML document.
 * @param {string} html
 * @returns {{ stylesheets: string[]; assets: Array<{ kind: string; url: string }> }}
 */
function extractHtmlAssets(html) {
  const stylesheets = [];
  const assets = [];

  const linkRe = /<link\b([^>]+)>/gi;
  let match;
  while ((match = linkRe.exec(html)) !== null) {
    const attrs = match[1];
    const relMatch = attrs.match(/\brel=["']([^"']+)["']/i);
    const hrefMatch = attrs.match(/\bhref=["']([^"']+)["']/i);
    if (!relMatch || !hrefMatch) continue;
    const relTokens = relMatch[1].toLowerCase().split(/\s+/);
    const href = hrefMatch[1].trim();
    if (isExternalOrInline(href)) continue;

    if (relTokens.includes('stylesheet')) {
      stylesheets.push(href);
      assets.push({ kind: 'stylesheet', url: href });
    } else if (relTokens.includes('modulepreload') || relTokens.includes('preload')) {
      assets.push({ kind: 'preload', url: href });
    }
  }

  const tagAttrPatterns = [
    { kind: 'script', re: /<script\b[^>]*\bsrc=["']([^"']+)["']/gi },
    { kind: 'img', re: /<img\b[^>]*\bsrc=["']([^"']+)["']/gi },
    { kind: 'video', re: /<video\b[^>]*\bsrc=["']([^"']+)["']/gi },
    { kind: 'poster', re: /<video\b[^>]*\bposter=["']([^"']+)["']/gi },
    { kind: 'source', re: /<source\b[^>]*\bsrc=["']([^"']+)["']/gi },
    { kind: 'track', re: /<track\b[^>]*\bsrc=["']([^"']+)["']/gi },
    { kind: 'audio-clip', re: /\bdata-play-src=["']([^"']+)["']/gi },
  ];

  for (const { kind, re } of tagAttrPatterns) {
    while ((match = re.exec(html)) !== null) {
      const url = match[1].trim();
      if (!isExternalOrInline(url)) {
        assets.push({ kind, url });
      }
    }
  }

  return { stylesheets, assets };
}

/**
 * Verifies a built static `dist/` directory for broken CSS, missing assets, and base-path drift.
 *
 * @param {{
 *   distDir: string;
 *   base: string;
 *   expectedBase?: string;
 *   minTotalCssBytes?: number;
 *   requiredCssTokens?: readonly string[];
 * }} options
 * @returns {{
 *   ok: boolean;
 *   errors: string[];
 *   stats: { htmlFiles: number; cssFiles: number; totalCssBytes: number; checkedAssets: number };
 * }}
 */
export function verifyDist({
  distDir,
  base,
  expectedBase,
  minTotalCssBytes = MIN_TOTAL_CSS_BYTES,
  requiredCssTokens = REQUIRED_CSS_TOKENS,
}) {
  const errors = [];
  const normBase = normalizeBase(base);
  const normExpected = expectedBase ? normalizeBase(expectedBase) : null;

  if (normExpected && normBase !== normExpected) {
    errors.push(
      `Base path mismatch: built with base "${normBase}", but target repository expects "${normExpected}".`,
    );
  }

  if (!fs.existsSync(distDir)) {
    errors.push(`Missing build output directory: ${distDir}`);
    return {
      ok: false,
      errors,
      stats: { htmlFiles: 0, cssFiles: 0, totalCssBytes: 0, checkedAssets: 0 },
    };
  }

  const htmlFiles = walkFiles(distDir, '.html');
  if (htmlFiles.length === 0) {
    errors.push(`No built HTML pages found in ${distDir}`);
  }

  let checkedAssets = 0;

  for (const htmlFile of htmlFiles) {
    const relPage = path.relative(distDir, htmlFile);
    const html = fs.readFileSync(htmlFile, 'utf8');
    const { stylesheets, assets } = extractHtmlAssets(html);

    if (relPage !== '404.html' && stylesheets.length === 0) {
      errors.push(`${relPage}: missing <link rel="stylesheet"> (page would render unstyled).`);
    }

    for (const { kind, url } of assets) {
      checkedAssets += 1;
      if (url.startsWith('/')) {
        const distRel = mapAssetUrlToDistRel(url, normBase);
        if (distRel === null) {
          errors.push(
            `${relPage}: ${kind} "${url}" does not start with configured base "${normBase}/" (cross-repo asset link).`,
          );
          continue;
        }
        const assetFile = path.join(distDir, distRel);
        if (!fs.existsSync(assetFile)) {
          errors.push(`${relPage}: missing ${kind} asset "${url}" (expected ${assetFile}).`);
        } else if (fs.statSync(assetFile).size === 0) {
          errors.push(`${relPage}: empty 0-byte ${kind} asset "${url}".`);
        }
      } else {
        const cleanRel = url.split('#', 1)[0].split('?', 1)[0];
        const assetFile = path.resolve(path.dirname(htmlFile), cleanRel);
        if (!fs.existsSync(assetFile)) {
          errors.push(`${relPage}: missing relative ${kind} asset "${url}".`);
        } else if (fs.statSync(assetFile).size === 0) {
          errors.push(`${relPage}: empty 0-byte relative ${kind} asset "${url}".`);
        }
      }
    }
  }

  const cssFiles = walkFiles(distDir, '.css');
  let totalCssBytes = 0;
  let combinedCss = '';

  for (const cssFile of cssFiles) {
    const relCss = path.relative(distDir, cssFile);
    const cssText = fs.readFileSync(cssFile, 'utf8');
    const size = Buffer.byteLength(cssText, 'utf8');
    totalCssBytes += size;
    combinedCss += `\n${cssText}`;

    if (size === 0) {
      errors.push(`${relCss}: stylesheet is 0 bytes.`);
      continue;
    }

    const urlRe = /url\(\s*(['"]?)([^'")]+)\1\s*\)/gi;
    let urlMatch;
    while ((urlMatch = urlRe.exec(cssText)) !== null) {
      const assetUrl = urlMatch[2].trim();
      if (isExternalOrInline(assetUrl)) continue;
      checkedAssets += 1;
      let assetFile;
      if (assetUrl.startsWith('/')) {
        const distRel = mapAssetUrlToDistRel(assetUrl, normBase);
        if (distRel === null) {
          errors.push(
            `${relCss}: CSS url("${assetUrl}") does not start with configured base "${normBase}/".`,
          );
          continue;
        }
        assetFile = path.join(distDir, distRel);
      } else {
        const cleanRel = assetUrl.split('#', 1)[0].split('?', 1)[0];
        assetFile = path.resolve(path.dirname(cssFile), cleanRel);
      }
      if (!fs.existsSync(assetFile)) {
        errors.push(`${relCss}: missing CSS url("${assetUrl}") (expected ${assetFile}).`);
      } else if (fs.statSync(assetFile).size === 0) {
        errors.push(`${relCss}: empty 0-byte CSS url("${assetUrl}").`);
      }
    }
  }

  if (cssFiles.length === 0) {
    errors.push(`No built CSS files found in ${distDir}.`);
  } else if (totalCssBytes < minTotalCssBytes) {
    errors.push(
      `Total built CSS size (${totalCssBytes} bytes) is below minimum threshold (${minTotalCssBytes} bytes).`,
    );
  }

  for (const token of requiredCssTokens) {
    if (!combinedCss.includes(token)) {
      errors.push(`Built CSS bundles are missing required custom design token "${token}".`);
    }
  }

  return {
    ok: errors.length === 0,
    errors,
    stats: {
      htmlFiles: htmlFiles.length,
      cssFiles: cssFiles.length,
      totalCssBytes,
      checkedAssets,
    },
  };
}

/**
 * CLI entrypoint when executed directly (`node scripts/verify-dist.mjs`).
 */
const isDirectRun =
  process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isDirectRun) {
  const __dirname = path.dirname(fileURLToPath(import.meta.url));
  const siteRoot = path.resolve(__dirname, '..');
  const distDir = path.join(siteRoot, 'dist');
  const base = resolveSiteBase(process.env);
  const expectedBase = process.env.EXPECTED_BASE?.trim()
    ? normalizeBase(process.env.EXPECTED_BASE)
    : process.env.GITHUB_REPOSITORY?.trim()
      ? resolveSiteBase({ GITHUB_REPOSITORY: process.env.GITHUB_REPOSITORY })
      : undefined;

  const result = verifyDist({ distDir, base, expectedBase });
  if (!result.ok) {
    console.error(`[verify-dist] FAILED (${result.errors.length} error(s)) for base "${base}":`);
    for (const err of result.errors) {
      console.error(`  - ${err}`);
    }
    process.exit(1);
  }
  console.log(
    `[verify-dist] OK: ${result.stats.htmlFiles} HTML pages, ${result.stats.cssFiles} CSS bundles (${result.stats.totalCssBytes} bytes), ${result.stats.checkedAssets} asset references verified for base "${base}".`,
  );
}
