import { test, expect } from "@playwright/test";
import { loginAsAdmin } from "./helpers/auth";

test.beforeEach(async ({ page }) => {
  // Exercise built-in agents with an empty live catalog and no runtime records.
  await page.route(
    (url) =>
      url.pathname === "/api/v1/agents" ||
      url.pathname === "/api/operator/control-plane/agents",
    (route) =>
      route.request().method() === "GET"
        ? route.fulfill({ json: { agents: [], total: 0 } })
        : route.fallback(),
  );
  await loginAsAdmin(page, "/en/agents");
});

test.describe("Fleet Overview page", () => {
  test("loads the fleet overview page", async ({ page }) => {
    await expect(page).toHaveURL(/\/en\/agents/);
    await expect(page.getByRole("heading", { name: "Agent Fleet" })).toBeVisible();
  });

  test("displays agent cards grouped by domain", async ({ page }) => {
    await expect(page.getByRole("heading", { name: "Product" })).toBeVisible();
    await expect(page.getByRole("button", { name: /Requirement Manager/i })).toBeVisible();
  });

  test("filters agents by search query", async ({ page }) => {
    const searchInput = page.getByPlaceholder(/search/i);
    await searchInput.fill("Requirement");
    await expect(searchInput).toHaveValue("Requirement");
    await expect(page.getByRole("button", { name: /Requirement Manager/i })).toBeVisible();
  });
});

test.describe("Agent Detail page", () => {
  test("navigates to agent detail from fleet overview", async ({ page }) => {
    await page.getByRole("button", { name: /Requirement Manager/i }).click();
    await expect(page).toHaveURL(/\/en\/agents\/requirement-manager/);
  });

  test("displays agent detail with tabs", async ({ page }) => {
    await page.goto("/en/agents/requirement-manager");
    await expect(page.getByRole("heading", { name: "Requirement Manager" })).toBeVisible();
    await expect(page.getByRole("tab", { name: /overview/i })).toBeVisible();
    await expect(page.getByRole("tab", { name: "Run history", exact: true })).toBeVisible();
    await expect(page.getByRole("tab", { name: "Run settings", exact: true })).toBeVisible();
  });

  test("navigates between agent detail tabs", async ({ page }) => {
    await page.route(
      (url) =>
        url.pathname === "/api/operator/control-plane/runs" &&
        url.searchParams.get("agent_id") === "requirement-manager",
      (route) => route.fulfill({ json: { runs: [], total: 0 } }),
    );
    await page.goto("/en/agents/requirement-manager");

    await page.getByRole("tab", { name: "Run history", exact: true }).click();
    const historyPanel = page.getByRole("tabpanel", { name: "Run history", exact: true });
    await expect(historyPanel.getByText("No run history recorded for this agent.")).toBeVisible();

    await page.getByRole("tab", { name: "Run settings", exact: true }).click();
    const settingsPanel = page.getByRole("tabpanel", { name: "Run settings", exact: true });
    await settingsPanel.getByText("Advanced runtime details", { exact: true }).click();
    await expect(settingsPanel.getByText("Agent ID", { exact: true })).toBeVisible();
    await expect(settingsPanel.getByText("requirement-manager", { exact: true })).toBeVisible();
  });

  test("shows breadcrumb navigation on agent detail", async ({ page }) => {
    await page.goto("/en/agents/requirement-manager");
    const breadcrumb = page.getByRole("navigation", { name: /breadcrumb/i });
    await expect(breadcrumb.getByRole("link", { name: "Fleet" })).toBeVisible();
  });
});
