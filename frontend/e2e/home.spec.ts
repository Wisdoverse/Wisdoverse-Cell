import { test, expect } from "@playwright/test";
import { loginAsAdmin } from "./helpers/auth";

test.describe("Home page", () => {
  test.beforeEach(async ({ page }) => {
    await loginAsAdmin(page, "/en/home");
  });

  test("redirects root to /home", async ({ page }) => {
    await page.goto("/en");
    await page.waitForLoadState("domcontentloaded");

    const url = new URL(page.url());
    if (url.pathname === "/en/login") {
      expect(url.searchParams.get("callbackUrl")).toBe("/en/home");
    } else {
      expect(url.pathname).toBe("/en/home");
    }
  });

  test("displays the command center greeting", async ({ page }) => {
    await expect(
      page.getByRole("heading", { level: 1, name: /^Good (morning|afternoon|evening)$/ }),
    ).toBeVisible();
  });

  test("displays agent fleet grid", async ({ page }) => {
    await expect(page.getByText("Agent Fleet")).toBeVisible();
  });

  test("navigates to fleet overview from home", async ({ page }) => {
    await page.locator('[data-sidebar="sidebar"]').getByRole("link", { name: "Fleet" }).click();
    await expect(page).toHaveURL(/\/en\/agents/);
  });

  test("displays pending approvals section", async ({ page }) => {
    await expect(page.getByRole("heading", { name: /^Pending Approvals(?:\s*\((?:≥\d+|\d+\+?)\))?$/ })).toBeVisible();
  });

  test("displays recent activity section", async ({ page }) => {
    await expect(page.getByRole("heading", { name: "Recent Activity" })).toBeVisible();
  });
});
