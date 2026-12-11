import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react()],
  css: { postcss: { plugins: [] } },
  server: {
    host: "127.0.0.1",
    strictPort: true,
    proxy: {
      "/v1": {
        target: process.env.RELIANT_API_URL ?? "http://127.0.0.1:8000",
      },
    },
  },
});
