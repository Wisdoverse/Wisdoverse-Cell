import { expect, type Page } from "@playwright/test";

export async function confirmReviewedIntake(page: Page, requirementId: string) {
  await page.getByRole("button", { name: "Confirm Requirement", exact: true }).click();
  const [confirmation] = await Promise.all([
    page.waitForResponse((response) =>
      response.request().method() === "PUT" &&
      new URL(response.url()).pathname === `/api/operator/requirements/${requirementId}/delivery-confirm`,
    ),
    page.getByRole("dialog").getByRole("button", { name: "Confirm", exact: true }).click(),
  ]);
  expect(confirmation.ok(), await confirmation.text()).toBe(true);
}
