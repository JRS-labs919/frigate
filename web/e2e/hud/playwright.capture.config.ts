/**
 * Capture config for the HUD overhaul screenshots. Extends the system Chrome
 * config (its own preview port, never the default 4173) and points at this
 * folder only, so the capture never runs as part of the default suite.
 *
 *   npm run e2e:build
 *   npx playwright test --config e2e/hud/playwright.capture.config.ts
 */
import { defineConfig } from "@playwright/test";
import base from "../playwright.chrome.config";

export default defineConfig({
  ...base,
  testDir: ".",
  testMatch: /capture\.spec\.ts$/,
  timeout: 120_000,
  retries: 0,
  use: { ...base.use, trace: "off", screenshot: "off" },
});
