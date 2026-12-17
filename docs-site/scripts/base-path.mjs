/**
 * Resolves the Astro `base` URL path for GitHub Pages project/user deployments
 * so copying docs-site across repositories (e.g. `manishkjs/gemini-live` vs.
 * `manishkjs/gemini_live_pipecat`) never emits cross-repo `/_astro/*.css` links.
 */

import fs from 'node:fs';
import path from 'node:path';

/**
 * Normalizes a URL base path to start with `/` and omit trailing slashes
 * (except for root `/`).
 * @param {string} raw
 * @returns {string}
 */
export function normalizeBase(raw) {
  const trimmed = String(raw ?? '').trim();
  if (!trimmed || trimmed === '/') {
    return '/';
  }
  const withLeading = trimmed.startsWith('/') ? trimmed : `/${trimmed}`;
  return withLeading.replace(/\/+$/, '') || '/';
}

/**
 * Parses `owner/repo` from a `.git/config` file's `origin` remote URL.
 * @param {string} gitConfigText
 * @returns {string | null}
 */
export function parseGitHubRepoFromGitConfig(gitConfigText) {
  const originSection = gitConfigText.match(/\[remote\s+"origin"\]([\s\S]*?)(?:\n\[|$)/);
  if (!originSection) return null;
  const urlMatch = originSection[1].match(/^\s*url\s*=\s*(.+)$/m);
  if (!urlMatch) return null;
  const url = urlMatch[1].trim();
  const repoMatch = url.match(/github\.com[:/]([^/\s]+\/[^/\s]+?)(?:\.git)?$/i);
  return repoMatch ? repoMatch[1] : null;
}

/**
 * Walks up from `startDir` looking for `.git/config` and parses the GitHub `owner/repo`.
 * @param {string} startDir
 * @returns {string | null}
 */
function detectGitHubRepoFromDisk(startDir) {
  let dir = path.resolve(startDir);
  for (let depth = 0; depth < 6; depth += 1) {
    const gitConfig = path.join(dir, '.git', 'config');
    if (fs.existsSync(gitConfig)) {
      return parseGitHubRepoFromGitConfig(fs.readFileSync(gitConfig, 'utf8'));
    }
    const parent = path.dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  return null;
}

/**
 * Converts a GitHub `owner/repo` string into its GitHub Pages base path.
 * @param {string} repo
 * @returns {string | null}
 */
function repoToBase(repo) {
  if (!repo || !repo.includes('/')) return null;
  const [owner, repoName] = repo.split('/');
  if (!owner || !repoName) return null;
  if (repoName.toLowerCase() === `${owner.toLowerCase()}.github.io`) {
    return '/';
  }
  return normalizeBase(`/${repoName}`);
}

/**
 * Resolves the site `base` path with precedence:
 *   1. Explicit `DOCS_BASE` env var
 *   2. GitHub Actions `GITHUB_REPOSITORY` (`owner/repo` -> `/repo`, or `/` for `owner.github.io`)
 *   3. Nearest `.git/config` GitHub `origin` remote URL (when `startDir` is provided or `process.cwd()`)
 *   4. Caller-provided `fallbackBase` (defaults to `/gemini-live`)
 *
 * @param {Record<string, string | undefined>} [env]
 * @param {string} [fallbackBase]
 * @param {string | null} [startDir]
 * @returns {string}
 */
export function resolveSiteBase(
  env = process.env,
  fallbackBase = '/gemini-live',
  startDir = process.cwd(),
) {
  const explicit = env.DOCS_BASE?.trim();
  if (explicit) {
    return normalizeBase(explicit);
  }
  const envRepo = repoToBase(env.GITHUB_REPOSITORY?.trim() ?? '');
  if (envRepo) {
    return envRepo;
  }
  if (startDir) {
    const diskRepo = repoToBase(detectGitHubRepoFromDisk(startDir) ?? '');
    if (diskRepo) {
      return diskRepo;
    }
  }
  return normalizeBase(fallbackBase);
}
