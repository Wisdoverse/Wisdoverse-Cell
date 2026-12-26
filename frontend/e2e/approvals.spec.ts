import { test, expect } from "@playwright/test";
import type { ControlPlaneApprovalListResponse } from "@/entities/control-plane";
import { loginAsAdmin } from "./helpers/auth";

test.describe("Approvals page", () => {
  test.beforeEach(async ({ page }) => {
    await page.route(
      (url) =>
        url.pathname === "/api/operator/control-plane/approvals" &&
        url.searchParams.get("status") === "pending",
      (route) => {
        if (route.request().method() !== "GET") return route.fallback();
        return route.fulfill({
          json: {
            approvals: [
              {
                approval_id: "approval_e2e",
                company_id: "company_e2e",
                category: "technical",
                status: "pending",
                requested_by: "agent:requirement-manager",
                source_agent_id: "requirement-manager",
                proposed_action: "Deploy the reviewed change",
                reason: "Operator review is required before deployment.",
                risk: "The service may restart.",
                rollback_note: "Restore the previous release.",
                affected_resources: ["staging service"],
                artifact_links: [],
                run_id: null,
                work_item_id: "work_e2e",
                goal_id: null,
                trace_id: null,
                resolved_by: null,
                resolved_at: null,
                expires_at: null,
                metadata: {},
                created_at: "2026-01-01T00:00:00Z",
                updated_at: "2026-01-01T00:00:00Z",
              },
            ],
          } satisfies ControlPlaneApprovalListResponse,
        });
      },
    );
    await loginAsAdmin(page, "/en/approvals");
  });

  test("loads the approvals page", async ({ page }) => {
    await expect(page).toHaveURL(/\/en\/approvals/);
    await expect(page.getByRole("heading", { name: "Approvals" })).toBeVisible();
  });

  test("displays filter tabs", async ({ page }) => {
    await expect(page.getByRole("tab", { name: /all/i })).toBeVisible();
    await expect(page.getByRole("tab", { name: /finance/i })).toBeVisible();
    await expect(page.getByRole("tab", { name: /technical/i })).toBeVisible();
  });

  test("filters approvals by type tab", async ({ page }) => {
    const financeTab = page.getByRole("tab", { name: /finance/i });
    await financeTab.click();
    await expect(financeTab).toHaveAttribute("aria-selected", "true");
  });

  test("shows approval cards with action buttons", async ({ page }) => {
    const main = page.getByRole("main");
    await expect(main.getByText("Deploy the reviewed change", { exact: true })).toBeVisible();
    await expect(main.getByRole("button", { name: "Approve", exact: true })).toBeVisible();
    await expect(main.getByRole("button", { name: "Reject", exact: true })).toBeVisible();
  });

  test("navigates to approvals from home page", async ({ page }) => {
    await page.goto("/en/home");
    await page.getByRole("link", { name: /view all/i }).first().click();
    await expect(page).toHaveURL(/\/en\/approvals/);
  });
});
