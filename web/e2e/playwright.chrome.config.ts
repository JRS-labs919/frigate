/**
 * Runs the e2e suite with the system Google Chrome instead of the bundled
 * Playwright Chromium, for machines where `npx playwright install` is not
 * wanted.
 *
 *   npm run e2e:build
 *   npx playwright test --config e2e/playwright.chrome.config.ts
 */
import { defineConfig } from "@playwright/test";
import base from "./playwright.config";

// a port of its own, so a different app already listening on the default
// preview port is never picked up by reuseExistingServer
const PORT = Number(process.env.E2E_PORT ?? 4319);

export default defineConfig({
  ...base,
  reporter: [["line"]],
  use: { ...base.use, baseURL: `http://localhost:${PORT}` },
  webServer: {
    ...base.webServer,
    command: `npx vite preview --port ${PORT} --strictPort`,
    port: PORT,
    reuseExistingServer: false,
  },
  projects: (base.projects ?? []).map((project) => ({
    ...project,
    use: { ...project.use, channel: "chrome" },
  })),
});
