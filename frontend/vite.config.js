import { defineConfig } from "vite";

// A bind mount from a Windows host delivers no file-change events to the
// container, so the Docker dev server has to poll or it keeps serving stale
// modules until it is restarted.
const usePolling = process.env.VITE_WATCH_POLLING === "true";

export default defineConfig({
  server: {
    host: "127.0.0.1",
    port: 5173,
    watch: usePolling ? { usePolling: true, interval: 300 } : undefined,
  },
  preview: {
    host: "127.0.0.1",
    port: 4173,
  },
});