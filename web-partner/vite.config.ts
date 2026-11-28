import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const apiTarget = process.env.PARTNER_API_PROXY || "http://127.0.0.1:8080";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5174,
    proxy: {
      "/api/partner": apiTarget,
    },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
  },
});
