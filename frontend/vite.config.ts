import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The dev server is pinned to the origin the backend allows by default
// (see CORS_ORIGINS in backend/app/core/config.py).
export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
  },
  build: {
    outDir: "dist",
    sourcemap: true,
  },
});
