// Dev-only preview config: serves the desktop UI with hot reload against the
// already-running local EDCA daemon (127.0.0.1:47821). The daemon normally
// serves dist/ and injects window.__EDCA_TOKEN__; this config reproduces both
// so UI work can be previewed without rebuilding dist/.
//   node node_modules/vite/bin/vite.js --config vite.preview.config.ts --port 3100 --strictPort
import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DAEMON = "http://127.0.0.1:47821";

async function readDaemonToken(): Promise<string> {
  try {
    const res = await fetch(DAEMON + "/");
    const html = await res.text();
    const m = html.match(/__EDCA_TOKEN__="([^"]+)"/);
    return m ? m[1] : "";
  } catch {
    return "";
  }
}

export default defineConfig(async () => {
  const token = await readDaemonToken();
  return {
    root: __dirname,
    plugins: [
      react(),
      {
        name: "edca-token-inject",
        transformIndexHtml(html) {
          return html.replace("</head>", '<script>window.__EDCA_TOKEN__="' + token + '";</script></head>');
        },
      },
    ],
    clearScreen: false,
    // Per-checkout cache so parallel preview servers never share node_modules/.vite.
    cacheDir: path.resolve(__dirname, ".vite-cache"),
    server: {
      host: "127.0.0.1",
      port: 3100,
      strictPort: true,
      // Editor atomic saves create transient *.tmpdir folders; watching them crashes chokidar (EBUSY).
      watch: {
        ignored: ["**/node_modules/**", "**/.git/**", "**/dist/**", "**/*.tmpdir/**", "**/.*.tmpdir/**", "**/*.tmp"],
      },
      proxy: {
        "/api": { target: DAEMON, changeOrigin: true },
      },
    },
  };
});
