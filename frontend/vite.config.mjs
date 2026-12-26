import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { resolveStockExpertApiPort, resolveStockExpertUiPort } from "./config/local-api.mjs";

const apiPort = resolveStockExpertApiPort();

// Shared by `vite` and `vite preview`. The API trusts only this port, so never
// drift to the next free one, and pass the browser's Host through so the API can
// check it (a string target would rewrite it). The UI is same-origin, and Vite's
// default CORS would let any other localhost page read the proxied API.
const loopback = {
  host: "127.0.0.1",
  port: Number(resolveStockExpertUiPort()),
  strictPort: true,
  cors: false,
  proxy: {
    "/api": { target: `http://127.0.0.1:${apiPort}`, changeOrigin: false },
  },
};

export default defineConfig({
  optimizeDeps: {
    include: ["react", "react-dom/client"],
  },
  server: {
    ...loopback,
    warmup: {
      clientFiles: ["./src/main.tsx"],
    },
  },
  preview: loopback,
  plugins: [react()],
});
