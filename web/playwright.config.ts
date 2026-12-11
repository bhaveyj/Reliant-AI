import { defineConfig } from "@playwright/test";
import { fileURLToPath } from "node:url";

const api = "http://127.0.0.1:8109";
const frontend = "http://127.0.0.1:4173";
const python = process.env.RELIANT_PYTHON ?? "python";

export default defineConfig({
  testDir: "./tests",
  workers: 1,
  timeout: 55_000,
  expect: { timeout: 10_000 },
  use: {
    baseURL: frontend,
    browserName: "chromium",
    viewport: { width: 1360, height: 975 },
    launchOptions: { executablePath: process.env.RELIANT_CHROME_PATH },
    trace: "retain-on-failure",
  },
  webServer: [
    {
      command: `"${python}" demo.py --port 8109 --sample-cases`,
      cwd: fileURLToPath(new URL(".", import.meta.url)),
      url: `${api}/openapi.json`,
      timeout: 30_000,
    },
    {
      command: "npm run dev -- --port 4173",
      env: { RELIANT_API_URL: api },
      url: frontend,
      timeout: 30_000,
    },
  ],
});
