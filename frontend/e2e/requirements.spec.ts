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

test.describe("Requirement status links", () => {
  const pagePath = "/en/requirements";
  const listPath = /\/api\/v1\/requirements(?:\?.*)?$/;
  const statusLabels = { pending: "Pending", confirmed: "Confirmed", rejected: "Rejected" };
  const statuses = ["pending", "confirmed", "rejected", "unknown"] as const;
  const statusLists = [
    [],
    ...statuses.map((status) => [status]),
    ...statuses.flatMap((first) => statuses.map((second) => [first, second])),
  ];

  test.beforeEach(async ({ page }) => {
    await page.route(listPath, (route) => route.fulfill({
      json: { items: [], total: 0, page: 1, page_size: 20 },
    }));
    await loginAsAdmin(page, "/en/dashboard");
  });

  test("opens the localized pending list from the dashboard", async ({ page }) => {
    const [firstRequest] = await Promise.all([
      page.waitForRequest(listPath),
      page.getByRole("button", { name: "Review Requirements", exact: true }).click(),
    ]);
    expect(new URL(firstRequest.url()).searchParams.getAll("status"), "First list request status").toEqual(["pending"]);
    await expect(page).toHaveURL(`${pagePath}?status=pending`);
    await expect(page.getByRole("main").getByRole("combobox").filter({ hasText: /^Pending$/ })).toBeVisible();
  });

  for (const values of statusLists) {
    const statusList = values.join(", ") || "no status";
    test(`applies the requirement status from a localized link with ${statusList}`, async ({ page }) => {
      const expectedStatus = values.length === 1 && values[0] !== "unknown" ? values[0] : undefined;
      const query = new URLSearchParams(values.map((value) => ["status", value])).toString();
      const url = query ? `${pagePath}?${query}` : pagePath;
      const [firstRequest] = await Promise.all([page.waitForRequest(listPath), page.goto(url)]);
      expect(new URL(firstRequest.url()).searchParams.getAll("status"), "First list request status")
        .toEqual(expectedStatus ? [expectedStatus] : []);

      const filters = page.getByRole("main").getByRole("combobox");
      const allStatuses = filters.filter({ hasText: /^All Status$/ });
      const label = expectedStatus ? statusLabels[expectedStatus] : "All Status";
      const statusFilter = filters.filter({ hasText: new RegExp(`^${label}$`) });
      await expect(statusFilter).toBeVisible();

      if (expectedStatus) {
        await statusFilter.click();
        const [clearedRequest] = await Promise.all([
          page.waitForRequest(listPath),
          page.getByRole("option", { name: "All Status", exact: true }).click(),
        ]);
        expect(new URL(clearedRequest.url()).searchParams.getAll("status"), "Cleared list request status").toEqual([]);
        await expect(allStatuses).toBeVisible();
        await expect(page).toHaveURL(pagePath);
      }
    });
  }
});

for (const action of ["Confirm", "Reject"] as const) {
  test(`submits one reviewed batch ${action.toLowerCase()} and refreshes the list`, async ({ page }) => {
    const listPath = "/api/v1/requirements";
    const batchPath = `${listPath}/batch/${action.toLowerCase()}`;
    const outcome = action === "Confirm" ? "Confirmed" : "Rejected";
    const reason = "Outside the release scope";
    const requirements = ["Review rollout", "Review alerts", "Review billing"].map((title, index) => ({
      id: `req_batch_${index + 1}`,
      title,
      description: "",
      source_quote: null,
      status: "pending",
      priority: "medium",
      category: "UI",
      source_meeting_ids: [],
      confirmed_by: null,
      confirmed_at: null,
      open_questions: [],
      history: [],
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    }));
    const selected = requirements.slice(0, 2);
    const requirementIds = selected.map(({ id }) => id);
    const writes: { method: string; path: string; body: unknown }[] = [];
    let decided = false;
    await page.route(/\/api\/v1\/requirements(?:[/?]|$)/, (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      const method = request.method();
      if (method === "GET" && path === listPath) {
        const items = requirements.map((item) => decided && requirementIds.includes(item.id)
          ? { ...item, status: outcome.toLowerCase() }
          : item);
        return route.fulfill({ json: { items, total: items.length, page: 1, page_size: 20 } });
      }
      if (method !== "GET") writes.push({ method, path, body: request.postDataJSON() });
      if (method !== "POST" || path !== batchPath) return route.abort();

      decided = true;
      return route.fulfill({ json: {
        total: requirementIds.length,
        succeeded: requirementIds.length,
        failed: 0,
        results: requirementIds.map((id) => ({ requirement_id: id, success: true, error: null })),
      } });
    });
    const pagePath = "/en/requirements";
    await loginAsAdmin(page, pagePath);

    const table = page.getByRole("table");
    const choices = selected.map(({ title }) => table.getByRole("checkbox", { name: `Select ${title}`, exact: true }));
    for (const choice of choices) {
      await choice.click();
      await expect(page).toHaveURL(pagePath);
      await expect(choice).toBeChecked();
    }

    const opener = page.getByRole("button", { name: `Batch ${action}`, exact: true });
    const dialog = page.getByRole("dialog", { name: `Batch ${action}` });
    const reasonInput = dialog.getByPlaceholder("Enter rejection reason...");
    await opener.click();
    await expect(dialog).toBeVisible();
    expect(writes).toEqual([]);

    if (action === "Reject") {
      await reasonInput.fill("Discard this draft");
      await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
      await expect(dialog).toBeHidden();

      const search = page.getByRole("textbox", { name: "Search current view...", exact: true });
      await search.fill(selected[0].title);
      await expect(choices[1]).toHaveCount(0);
      await expect(choices[0]).not.toBeChecked();
      await expect(opener).toBeHidden();
      await search.clear();
      for (const choice of choices) {
        await expect(choice).not.toBeChecked();
        await choice.click();
      }
      await opener.click();
      await expect(reasonInput).toHaveValue("");
      await reasonInput.fill(`  ${reason}  `);
    }

    expect(writes).toEqual([]);
    await dialog.getByRole("button", { name: action, exact: true }).click();
    for (const { title } of selected) {
      const row = table.getByRole("row").filter({ has: page.getByText(title, { exact: true }) });
      await expect(row.getByText(outcome, { exact: true })).toBeVisible();
    }
    expect(writes).toEqual([{
      method: "POST",
      path: batchPath,
      body: action === "Confirm"
        ? { requirement_ids: requirementIds, confirmed_by: "user" }
        : { requirement_ids: requirementIds, rejected_by: "user", reason },
    }]);
  });
}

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
