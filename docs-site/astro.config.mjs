// @ts-check
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import { resolveSiteBase } from './scripts/base-path.mjs';

// Deployed as a GitHub Pages *project* site.
// Base path auto-resolves from DOCS_BASE or GITHUB_REPOSITORY (e.g. /gemini-live
// or /gemini_live_pipecat) so every deployment loads its own self-contained CSS/JS.
const siteBase = resolveSiteBase(process.env, '/gemini-live');

export default defineConfig({
  site: 'https://manishkjs.github.io',
  base: siteBase,
  vite: {
    server: { allowedHosts: process.env.DEV_ALLOWED_HOSTS?.split(',') ?? true },
    preview: { allowedHosts: process.env.DEV_ALLOWED_HOSTS?.split(',') ?? true },
  },
  integrations: [
    starlight({
      title: 'Gemini Live',
      description:
        'Build production-grade, low-latency, interruptible voice agents on the Gemini Live API.',
      tableOfContents: false,
      social: [
        {
          icon: 'github',
          label: 'GitHub',
          href: 'https://github.com/manishkjs/gemini-live',
        },
      ],
      customCss: ['@fontsource-variable/inter', './src/styles/custom.css'],
      components: {
        ThemeProvider: './src/components/overrides/ThemeProvider.astro',
        ThemeSelect: './src/components/overrides/ThemeSelect.astro',
        Header: './src/components/overrides/Header.astro',
        Sidebar: './src/components/overrides/Sidebar.astro',
      },
      sidebar: [
        {
          label: 'Core guide',
          items: [
            { label: 'Executive overview', slug: 'executive-overview' },
            { label: 'Getting started', slug: 'getting-started' },
            { label: 'Architecture', slug: 'architecture' },
            { label: 'Audio engineering', slug: 'audio-engineering' },
            { label: 'Tools & function calling', slug: 'tools' },
            { label: 'Pricing & tokenomics', slug: 'pricing' },
            { label: 'Optimization patterns', slug: 'optimization' },
            { label: 'Prompt engineering', slug: 'prompt-optimization' },
            { label: 'Latency & pre-warming', slug: 'latency-and-telemetry' },
            { label: 'Evaluating Gemini Live', slug: 'evaluation' },
          ],
        },
        {
          label: 'Engineering blog',
          collapsed: false,
          items: [
            { label: 'All posts', slug: 'blog' },
            {
              label: 'We Blamed the LLM. It Was the Plumbing.',
              slug: 'blog/we-blamed-the-llm-it-was-the-plumbing',
            },
          ],
        },
        {
          label: 'Deep dives & reference',
          collapsed: false,
          items: [
            { label: 'Configuration reference', slug: 'gemini-live-configuration' },
            { label: 'Noise, background speech & VAD', slug: 'audio-engineering/noise-and-vad' },
            { label: 'Choosing a framework', slug: 'frameworks' },
            { label: 'Deployment', slug: 'deployment' },
            { label: 'Troubleshooting', slug: 'troubleshooting' },
            { label: 'Pricing calculator', slug: 'pricing-calculator' },
            { label: 'Voice Studio', slug: 'voice-playground' },
            { label: 'Prompt deep dive', slug: 'prompt-engineering' },
            { label: 'Pillar 1: Sliding window', slug: 'optimization/sliding-window' },
            { label: 'Pillar 2: Prompt cards & tools', slug: 'optimization/prompt-cards' },
            { label: 'Pillar 3: Lossless fact pruning', slug: 'optimization/history-pruning' },
            { label: 'Pillar 4: Cached TTS', slug: 'optimization/cached-tts' },
            { label: 'Agent Skill (SKILL.md)', slug: 'gemini-live-skill' },
          ],
        },
      ],
    }),
  ],
});
