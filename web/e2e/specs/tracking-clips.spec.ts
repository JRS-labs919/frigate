/**
 * Tracking Clips page tests -- MEDIUM tier.
 *
 * Navigation entry (only when a camera saves tracking clips), clip grid
 * grouped by day, the player dialog with download and delete, and the
 * empty state.
 */

import { test, expect, type FrigateApp } from "../fixtures/frigate-test";

const CLIPS = [
  {
    day: "2026-11-28",
    file: "18-04-41_front_door_jake.mp4",
    camera: "front_door",
    subject: "jake",
    start_time: 1795906481,
    duration: 42.5,
    size: 12582912,
    thumbnail: true,
  },
  {
    day: "2026-11-27",
    file: "09-15-00_front_door_person.mp4",
    camera: "front_door",
    subject: "person",
    start_time: 1795788900,
    duration: null,
    size: 2097152,
    thumbnail: false,
  },
];

const CLIPS_ENABLED = {
  cameras: {
    front_door: {
      onvif: { autotracking: { clips: { enabled: true } } },
    },
  },
};

async function mockClips(app: FrigateApp, clips: unknown[]) {
  let current = clips;
  const deleted: string[] = [];

  await app.page.route("**/api/tracking_clips", (route) =>
    route.fulfill({ json: current }),
  );
  await app.page.route("**/api/tracking_clips/**", (route) => {
    if (route.request().method() === "DELETE") {
      deleted.push(route.request().url());
      current = [];
      return route.fulfill({ json: { success: true } });
    }

    // thumbnails and video: an empty body is enough for layout
    return route.fulfill({ status: 200, body: "" });
  });

  return deleted;
}

test.describe("Tracking Clips @medium", () => {
  test("nav entry appears only when a camera saves clips", async ({
    frigateApp,
  }) => {
    test.skip(frigateApp.isMobile, "Rail entry is desktop-only");
    await frigateApp.goto("/");
    await expect(frigateApp.page.locator('a[href="/tracking"]')).toHaveCount(0);
  });

  test("nav entry opens the page", async ({ frigateApp }) => {
    test.skip(frigateApp.isMobile, "Rail entry is desktop-only");
    await frigateApp.installDefaults({ config: CLIPS_ENABLED });
    await mockClips(frigateApp, CLIPS);
    await frigateApp.goto("/");
    await frigateApp.page.locator('a[href="/tracking"]').first().click();
    await expect(frigateApp.page).toHaveURL(/\/tracking/);
    await expect(
      frigateApp.page.getByRole("heading", { name: "Tracking Clips" }),
    ).toBeVisible();
  });

  test("clips are grouped by day, newest first", async ({ frigateApp }) => {
    await mockClips(frigateApp, CLIPS);
    await frigateApp.goto("/tracking");

    const days = frigateApp.page.locator("section[aria-label]");
    await expect(days).toHaveCount(2);
    await expect(days.nth(0)).toHaveAttribute("aria-label", "2026-11-28");
    await expect(days.nth(0).getByRole("button")).toHaveCount(1);
    await expect(
      frigateApp.page.getByRole("button", { name: /Play clip of jake/i }),
    ).toBeVisible();
  });

  test("clip opens a player with download and delete", async ({
    frigateApp,
  }) => {
    const deleted = await mockClips(frigateApp, CLIPS);
    await frigateApp.goto("/tracking");
    await frigateApp.page
      .getByRole("button", { name: /Play clip of jake/i })
      .click();

    const dialog = frigateApp.page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    await expect(
      dialog.getByRole("link", { name: "Download" }),
    ).toHaveAttribute(
      "href",
      /tracking_clips\/2026-11-28\/18-04-41_front_door_jake\.mp4\?download=true$/,
    );

    await dialog.getByRole("button", { name: "Delete" }).click();
    await frigateApp.page
      .getByRole("alertdialog")
      .getByRole("button", { name: "Delete" })
      .click();

    await expect(
      frigateApp.page.getByText("No tracking clips yet"),
    ).toBeVisible();
    expect(deleted).toHaveLength(1);
    expect(deleted[0]).toContain(
      "tracking_clips/2026-11-28/18-04-41_front_door_jake.mp4",
    );
  });

  test("empty state", async ({ frigateApp }) => {
    await mockClips(frigateApp, []);
    await frigateApp.goto("/tracking");
    await expect(
      frigateApp.page.getByText("No tracking clips yet"),
    ).toBeVisible();
  });
});

test.describe("Tracking Clips — mobile @medium @mobile", () => {
  test("page renders without horizontal overflow", async ({ frigateApp }) => {
    test.skip(!frigateApp.isMobile, "Mobile-only layout check");
    await mockClips(frigateApp, CLIPS);
    await frigateApp.goto("/tracking");
    await expect(
      frigateApp.page.getByRole("button", { name: /Play clip of jake/i }),
    ).toBeVisible();
    const overflow = await frigateApp.page.evaluate(
      () =>
        document.documentElement.scrollWidth -
        document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(1);
  });
});
