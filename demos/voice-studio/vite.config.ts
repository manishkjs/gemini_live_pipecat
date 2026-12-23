import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";
import { readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath, URL } from "node:url";
import { brotliCompressSync, constants, gzipSync } from "node:zlib";

/** Write .br and .gz copies of built JS and CSS; server/static_assets.py serves them. */
function precompressAssets(): Plugin {
  let assetsDir = "";
  return {
    name: "precompress-assets",
    apply: "build",
    configResolved(config) {
      assetsDir = join(config.root, config.build.outDir, config.build.assetsDir);
    },
    closeBundle() {
      for (const name of readdirSync(assetsDir)) {
        if (!/\.(js|css)$/.test(name)) continue;
        const path = join(assetsDir, name);
        const source = readFileSync(path);
        const params = { [constants.BROTLI_PARAM_QUALITY]: constants.BROTLI_MAX_QUALITY };
        writeFileSync(`${path}.br`, brotliCompressSync(source, { params }));
        writeFileSync(`${path}.gz`, gzipSync(source, { level: 9 }));
      }
    },
  };
}

export default defineConfig({
  resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
  server: {
    allowedHosts: true,
    proxy: {
      "/connect": {
        target: "http://127.0.0.1:7860",
        changeOrigin: true,
      },
      "/persona-prompt": {
        target: "http://127.0.0.1:7860",
        changeOrigin: true,
      },
      "/api": {
        target: "http://127.0.0.1:7860",
        changeOrigin: true,
      },
      "/diagnostics": {
        target: "http://127.0.0.1:7860",
        changeOrigin: true,
      },
      "/ws": {
        target: "ws://127.0.0.1:7860",
        ws: true,
        changeOrigin: true,
      },
    },
  },
  plugins: [
    react(),
    precompressAssets(),
    {
      name: "sni-mismatch-handler",
      configureServer(server) {
        server.middlewares.use((req, res, next) => {
          const gfeInfo = req.headers["x-google-gfe-frontline-info"];
          if (gfeInfo && typeof gfeInfo === "string") {
            const host = (req.headers.host || "").split(":")[0].toLowerCase();
            const match = gfeInfo.match(/(?:^|,)\s*sni=([^,]+)/i);
            if (match && match[1]) {
              const sni = match[1].trim().toLowerCase();
              if (sni && host && sni !== host) {
                res.statusCode = 421;
                res.end("Misdirected Request");
                return;
              }
            }
          }
          next();
        });
      },
    },
  ],
});
