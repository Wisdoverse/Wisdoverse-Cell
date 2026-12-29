import { expect, test } from "@playwright/test";
import { loginAsAdmin } from "./helpers/auth";

const requirementsPath = "/en/requirements";
const titles = ["Review checklist", "Review summary"];
const requirements = titles.map((title, index) => ({
  id: `focus-${index + 1}`,
  title,
  status: "pending",
  priority: "medium",
  category: "UI",
  open_questions: [],
  created_at: "2026-01-01T00:00:00Z",
}));

test.use({ reducedMotion: "reduce", serviceWorkers: "block" });

test.beforeEach(async ({ page, baseURL }) => {
  const origin = new URL(baseURL!).origin;
  await page.route("**/*", (route) => {
    const { origin: requestOrigin, pathname } = new URL(route.request().url());
    if (requestOrigin !== origin) return route.abort();
    if (!pathname.startsWith("/api/") || pathname.startsWith("/api/auth/")) {
      return route.continue();
    }
    if (route.request().method() !== "GET") return route.abort();
    if (pathname === "/api/v1/requirements") {
      return route.fulfill({
        json: { items: requirements, total: requirements.length, page: 1, page_size: 20 },
      });
    }
    if (pathname === "/api/operator/control-plane/approvals") {
      return route.fulfill({ json: { approvals: [], total: 0 } });
    }
    if (pathname === "/api/v1/events/stream") return route.fulfill({ status: 204 });
    return route.abort();
  });
  await loginAsAdmin(page, requirementsPath);
  await expect(page.getByText(titles[0], { exact: true })).toBeVisible();
});

test.describe("Mobile sidebar", () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });

  test("closes after selecting a destination", async ({ page }) => {
    const toggle = page.getByRole("button", { name: "Toggle Sidebar" });
    const drawer = page.getByRole("dialog", { name: "Sidebar" });
    const ingest = drawer.getByRole("link", { name: "Ingest", exact: true });

    for (let selection = 0; selection < 2; selection += 1) {
      await toggle.tap();
      await ingest.tap();
      await page.waitForURL("/en/ingest");
      await expect(drawer).toBeHidden();
      await expect(page.getByRole("heading", { name: "Content Ingest", exact: true })).toBeVisible();
    }
  });

  test("restores toggle focus after Escape", async ({ page }) => {
    const toggle = page.getByRole("button", { name: "Toggle Sidebar" });
    const drawer = page.getByRole("dialog", { name: "Sidebar" });

    await toggle.press("Enter");
    await expect(drawer).toBeVisible();
    await expect.poll(() => drawer.evaluate((element) => element.contains(document.activeElement)))
      .toBe(true);
    await page.keyboard.press("Tab");
    await page.keyboard.press("Escape");
    await expect(drawer).toBeHidden();
    await expect(toggle).toBeFocused();
  });
});

test("toggles the desktop sidebar with Ctrl+B", async ({ page }) => {
  const link = page.getByRole("link", { name: "Requirements", exact: true, disabled: false });

  await expect(link).toBeInViewport();
  await page.keyboard.press("Control+b");
  await expect(link).not.toBeInViewport();
  await page.keyboard.press("Control+b");
  await expect(link).toBeInViewport();
});

const orders = [titles, [...titles].reverse()];
for (const order of orders) {
  test(`dismisses requirement confirmations starting with ${order[0]} and restores focus`, async ({ page }) => {
    const writes: string[] = [];
    page.on("request", (request) => {
      const { pathname } = new URL(request.url());
      if (pathname.startsWith("/api/") && !pathname.startsWith("/api/auth/") && request.method() !== "GET") {
        writes.push(`${request.method()} ${pathname}`);
      }
    });
    const dialog = page.getByRole("dialog", { name: "Confirm Requirement" });
    const cancel = dialog.getByRole("button", { name: "Cancel", exact: true });

    for (const [index, title] of order.entries()) {
      const opener = page.getByRole("button", { name: `Confirm ${title}`, exact: true });
      const row = page.getByRole("row").filter({ has: opener });

      await opener.press("Enter");
      await expect(dialog).toBeVisible();
      await expect(cancel).toBeFocused();
      if (index === 0) {
        await cancel.click();
      } else {
        await page.keyboard.press("Escape");
      }
      await expect(dialog).toBeHidden();
      await expect(opener).toBeFocused();
      await expect(page).toHaveURL(requirementsPath);
      await expect(row.getByText("Pending", { exact: true })).toBeVisible();
      expect(writes).toEqual([]);
    }
  });
}
