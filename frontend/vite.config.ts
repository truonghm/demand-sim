import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig, loadEnv, type Connect, type ProxyOptions } from "vite";

// planning-demo seed writes a larger manifest. Only expose named version IDs.
function readVersions(file?: string) {
  if (!file) return {};
  const { versions } = JSON.parse(readFileSync(file, "utf8"));
  const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;
  for (const [name, id] of Object.entries(versions)) {
    if (!/^[\w.-]+$/.test(name) || typeof id !== "string" || !uuid.test(id)) {
      throw new Error("Invalid planning version manifest.");
    }
  }
  return versions;
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), ["AGENT_API_URL", "PLANNING_", "DEMO_SCRIPTED"]);
  const reviewer = env.PLANNING_REVIEWER_ID;
  const config = {
    scripted: env.DEMO_SCRIPTED === "true",
    hasReviewer: Boolean(reviewer),
    versions: readVersions(env.PLANNING_VERSIONS_FILE),
  };

  // Do not let a different site use the demo's client or reviewer identity.
  function localDemo(server: { middlewares: Connect.Server }) {
    server.middlewares.use((req, res, next) => {
      if (req.url !== "/demo-config" && !req.url?.startsWith("/v1/")) return next();
      const { origin, host, "sec-fetch-site": site } = req.headers;
      res.setHeader("Cache-Control", "no-store");
      if ((origin && origin !== `http://${host}`) || (site && site !== "same-origin" && site !== "none")) {
        res.writeHead(403).end();
        return;
      }
      if (req.url === "/demo-config") {
        res.setHeader("Content-Type", "application/json");
        res.end(JSON.stringify(config));
        return;
      }
      if (req.method === "POST" && req.headers["content-type"] !== "application/json") {
        res.writeHead(415).end();
        return;
      }
      delete req.headers.authorization;
      delete req.headers.cookie;
      delete req.headers["x-reviewer-id"];
      req.headers["x-client-id"] = env.PLANNING_CLIENT_ID || "demo";
      if (reviewer && req.method === "POST" && /^\/v1\/conversations\/[\da-f-]+\/decisions$/.test(req.url)) {
        req.headers["x-reviewer-id"] = reviewer;
      }
      next();
    });
  }

  const proxy: Record<string, ProxyOptions> = {
    "/v1/": {
      target: env.AGENT_API_URL || "http://127.0.0.1:8001",
      changeOrigin: true,
    },
  };
  const local = { host: "127.0.0.1", strictPort: true, cors: false, proxy };

  return {
    plugins: [react(), tailwindcss(), {
      name: "planning-demo",
      configureServer: localDemo,
      configurePreviewServer: localDemo,
    }],
    resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
    build: {
      rolldownOptions: {
        output: {
          codeSplitting: {
            groups: [
              { name: "react", test: /node_modules\/(react|react-dom|scheduler)\// },
              { name: "markdown", test: /node_modules\/(react-markdown|remark-gfm)\// },
              { name: "assistant-ui", test: /node_modules\/@assistant-ui\// },
            ],
          },
        },
      },
    },
    server: {
      ...local,
      fs: { deny: [".env", ".env.*", "*.{crt,pem,key}", "**/.git/**", "**/.demo/**"] },
      watch: { ignored: ["**/.demo/**"] },
    },
    preview: local,
  };
});
