import { test, expect } from "@playwright/test";
import { loginAsAdmin } from "./helpers/auth";

test.describe("Requirements page", () => {
  test.beforeEach(async ({ page }) => {
    await loginAsAdmin(page, "/en/requirements");
  });

  test("loads the requirements list page", async ({ page }) => {
    await expect(page).toHaveURL(/\/en\/requirements/);
    await expect(page.getByRole("heading", { name: "Requirements" })).toBeVisible();
  });

  test("displays list filters and table shell", async ({ page }) => {
    await expect(page.getByText("All Status")).toBeVisible();
    await expect(page.getByText("All Priority")).toBeVisible();
    await expect(page.getByText("All Category")).toBeVisible();
    await expect(page.getByRole("textbox", { name: "Search current view...", exact: true })).toBeVisible();
    await expect(page.getByRole("table")).toBeVisible();
  });

  test("keeps the operator on the list when changing a filter", async ({ page }) => {
    const filters = page.getByRole("main").getByRole("combobox");
    await filters.filter({ hasText: /^All Status$/ }).click();
    await page.getByRole("option", { name: "Pending", exact: true }).click();

    await expect(page).toHaveURL(/\/en\/requirements/);
    await expect(filters.filter({ hasText: /^Pending$/ })).toBeVisible();
  });
});

test("applies and clears the requirement status from a localized link", async ({ page }) => {
  const listPath = /\/api\/v1\/requirements(?:\?.*)?$/;
  await page.route(listPath, (route) => route.fulfill({
    json: { items: [], total: 0, page: 1, page_size: 20 },
  }));
  await loginAsAdmin(page, "/en/dashboard");

  const filters = page.getByRole("main").getByRole("combobox");
  const pending = filters.filter({ hasText: /^Pending$/ });
  const allStatuses = filters.filter({ hasText: /^All Status$/ });
  const [firstRequest] = await Promise.all([
    page.waitForRequest(listPath),
    page.getByRole("button", { name: "Review Requirements", exact: true }).click(),
  ]);
  expect(new URL(firstRequest.url()).searchParams.get("status"), "First list request status").toBe("pending");
  await expect(pending).toBeVisible();

  await pending.click();
  const [clearedRequest] = await Promise.all([
    page.waitForRequest(listPath),
    page.getByRole("option", { name: "All Status", exact: true }).click(),
  ]);
  expect(new URL(clearedRequest.url()).searchParams.has("status"), "Cleared list request status").toBe(false);
  await expect(allStatuses).toBeVisible();

  await expect(page).toHaveURL("/en/requirements");
  for (const query of ["status=unknown", "status=pending&status=confirmed"]) {
    const [request] = await Promise.all([
      page.waitForRequest(listPath),
      page.goto(`/en/requirements?${query}`),
    ]);
    expect(new URL(request.url()).searchParams.has("status"), query).toBe(false);
    await expect(allStatuses).toBeVisible();
  }
});

test("submits a human answer and refreshes the open questions", async ({ page }) => {
  const question = {
    id: "question-1",
    question: "Which region should the rollout use?",
    status: "open",
    context: null,
    answer: null,
    answered_by: null,
    created_at: "2026-01-01T00:00:00Z",
    answered_at: null,
  };
  const reply = { answer: "Use the EU region.", answered_by: "user" };
  const answerPath = `**/api/v1/questions/${question.id}/answer`;
  let answered = false;
  await page.route("**/api/v1/questions/open", (route) => route.fulfill({
    json: answered ? [] : [question],
  }));
  await page.route(answerPath, (route) => {
    answered = true;
    return route.fulfill({
      json: { ...question, ...reply, status: "answered", answered_at: "2026-01-02T00:00:00Z" },
    });
  });
  await loginAsAdmin(page, "/en/questions");

  await expect(page.getByText(question.question, { exact: true })).toBeVisible();
  await page.getByRole("textbox", { name: "Your answer" }).fill(`  ${reply.answer}  `);
  const [answerRequest] = await Promise.all([
    page.waitForRequest(answerPath),
    page.getByRole("button", { name: "Submit Answer" }).click(),
  ]);
  expect(answerRequest.method()).toBe("POST");
  expect(answerRequest.postDataJSON()).toEqual(reply);
  await expect(page.getByText("No pending questions", { exact: true })).toBeVisible();
});
