/**
 * HUD overhaul capture helper (not part of the default e2e suite, which only
 * runs e2e/specs). Opens every sitemap screen of the HUD overhaul against the
 * mocked backend, in dark and light, and writes PNGs named
 * `<screenID>-<name>-<theme>@<width>.png` into the run folder.
 *
 *   npm run e2e:build
 *   npx playwright test --config e2e/hud/playwright.capture.config.ts
 *
 * Output folder: HUD_CAPTURE_DIR, default
 * ../ui-design/hud-overhaul/11-build-qa/capture/build (relative to web/).
 */
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import type { Page } from "@playwright/test";
import { test, type FrigateApp } from "../fixtures/frigate-test";

const HERE = dirname(fileURLToPath(import.meta.url));

const OUT = resolve(
  process.env.HUD_CAPTURE_DIR ??
    resolve(HERE, "../../../ui-design/hud-overhaul/11-build-qa/capture/build"),
);

type Theme = "dark" | "light";

type Screen = {
  id: string;
  name: string;
  path: string;
  /** selector to wait for instead of #pageRoot */
  waitFor?: string;
  setup?: (app: FrigateApp) => Promise<void>;
  /** interaction after load, before the shot */
  act?: (page: Page, isDesktop: boolean) => Promise<void>;
  desktopOnly?: boolean;
  /** desktop viewport sizes to capture instead of 1920x1080 and 1280x800 */
  sizes?: [number, number][];
};

const playbackTime = Math.floor(Date.now() / 1000) - 300;

async function openSettingsMenu(page: Page, isDesktop: boolean) {
  if (isDesktop) {
    await page
      .locator("aside .mb-8 div[class*='cursor-pointer']")
      .first()
      .click();
  } else {
    await page
      .locator('[data-bottombar="true"] [aria-haspopup]')
      .first()
      .click();
  }
  await page.waitForSelector('[role="menu"], [role="dialog"]');
}

const SCREENS: Screen[] = [
  {
    id: "S00",
    name: "rail-dense",
    path: "/",
    sizes: [
      [1280, 800],
      [1366, 768],
    ],
    setup: (app) =>
      app.installDefaults({
        config: {
          face_recognition: { enabled: true },
          camera_groups: {
            yard: { cameras: ["backyard"], icon: "LuTrees", order: 2 },
            porch: { cameras: ["front_door"], icon: "", order: 3 },
          },
        },
      }),
  },
  { id: "S01", name: "live", path: "/" },
  { id: "S02", name: "camera", path: "/#front_door" },
  { id: "S03", name: "review", path: "/review" },
  {
    id: "S03",
    name: "recording",
    path: `/review?timestamp=front_door_${playbackTime}`,
  },
  { id: "S04", name: "explore", path: "/explore" },
  { id: "S05", name: "exports", path: "/export" },
  {
    id: "S05",
    name: "exports-empty",
    path: "/export",
    setup: (app) => app.installDefaults({ exports: [], cases: [] }),
  },
  { id: "S06", name: "faces-empty", path: "/faces" },
  { id: "S07", name: "classification", path: "/classification" },
  { id: "S08", name: "settings", path: "/settings" },
  { id: "S09", name: "system", path: "/system#general" },
  { id: "S09", name: "storage", path: "/system#storage" },
  { id: "S10", name: "logs", path: "/logs" },
  { id: "S11", name: "config", path: "/config" },
  { id: "S12", name: "chat", path: "/chat" },
  {
    id: "S13",
    name: "login",
    path: "/login.html",
    waitFor: "form",
  },
  {
    id: "S13",
    name: "login-empty-submit",
    path: "/login.html",
    waitFor: "form",
    act: async (page) => {
      await page.getByRole("button", { name: /login/i }).click();
    },
  },
  {
    id: "S13",
    name: "login-failed",
    path: "/login.html",
    waitFor: "form",
    setup: (app) =>
      app.page.route("**/api/login", (route) =>
        route.fulfill({ status: 401, json: { message: "Login failed" } }),
      ),
    act: async (page) => {
      await page.locator('input[name="user"]').fill("admin");
      await page.locator('input[name="password"]').fill("wrong");
      await page.getByRole("button", { name: /login/i }).click();
      await page.waitForSelector('[role="alert"]');
    },
  },
  { id: "S14", name: "unauthorized", path: "/unauthorized" },
  { id: "S14", name: "not-found", path: "/nonexistent-route" },
  { id: "S15", name: "replay", path: "/replay" },
  {
    id: "S00",
    name: "settings-menu",
    path: "/",
    act: openSettingsMenu,
  },
  {
    id: "S00",
    name: "account-menu",
    path: "/",
    act: async (page, isDesktop) => {
      if (isDesktop) {
        await page.locator('aside [aria-haspopup="menu"]').last().click();
      } else {
        await page
          .locator('[data-bottombar="true"] [aria-haspopup]')
          .last()
          .click();
      }
      await page.waitForSelector('[role="menu"], [role="dialog"]');
    },
  },
  {
    id: "S00",
    name: "restart-dialog",
    path: "/",
    act: async (page, isDesktop) => {
      await openSettingsMenu(page, isDesktop);
      await page
        .getByLabel(/restart/i)
        .first()
        .click();
      await page.waitForSelector('[role="alertdialog"]');
    },
  },
];

const THEMES: Theme[] = ["dark", "light"];

for (const screen of SCREENS) {
  for (const theme of THEMES) {
    test(`${screen.id} ${screen.name} ${theme}`, async ({
      frigateApp,
    }, testInfo) => {
      const page = frigateApp.page;
      const isDesktop = testInfo.project.name === "desktop";
      await page.addInitScript((t) => {
        window.localStorage.setItem(
          "frigate-ui-theme-v2",
          JSON.stringify({ theme: t, colorScheme: "theme-default" }),
        );
      }, theme);
      if (screen.setup) await screen.setup(frigateApp);

      const sizes: [number, number][] = isDesktop
        ? (screen.sizes ?? [
            [1920, 1080],
            [1280, 800],
          ])
        : [[390, 844]];
      for (const [width, height] of sizes) {
        if (isDesktop) {
          await page.setViewportSize({ width, height });
        }
        if (screen.waitFor) {
          await frigateApp.gotoAndWait(screen.path, screen.waitFor);
        } else {
          await frigateApp.goto(screen.path);
        }
        await page.evaluate(() => document.fonts.ready);
        // let lazy content, charts and transitions settle
        await page.waitForLoadState("networkidle").catch(() => undefined);
        await page.waitForTimeout(900); // e2e-lint-allow (capture only)
        if (screen.act) {
          await screen.act(page, isDesktop);
          await page.waitForTimeout(400); // e2e-lint-allow (capture only)
        }
        await page.screenshot({
          path: `${OUT}/${screen.id}-${screen.name}-${theme}@${width}.png`,
        });
      }
    });
  }
}
