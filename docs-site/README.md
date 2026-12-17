# Gemini Live Documentation (Moved)

The Gemini Live developer documentation site has moved to its dedicated repository and canonical URL so there is a single source of truth:

- **Live Documentation:** https://manishkjs.github.io/gemini-live/
- **Source Repository:** https://github.com/manishkjs/gemini-live

This directory only generates lightweight static redirect pages (`index.html`, `404.html`, and legacy route stubs) so older bookmarks under `https://manishkjs.github.io/gemini_live_pipecat/*` automatically forward to the matching page under `https://manishkjs.github.io/gemini-live/*`.

## Build & Test

```bash
node --test docs-site/build-redirect.test.mjs
node docs-site/build-redirect.mjs
```
