import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({ exportCompanyTemplate: vi.fn(), importCompanyTemplate: vi.fn() }));
vi.mock("../api/company-templates", () => api);
import { CompanyTemplatePanel } from "./company-template-panel";

const template = {
  schema_version: "1.0",
  company: { name: "Portable", mission: "Review" },
  goals: [],
  roles: [{ local_key: "editor", display_name: "Editor", role: "editor", permissions: ["write"] }],
  playbooks: [],
};
const templateJson = JSON.stringify(template);
const otherTemplateJson = JSON.stringify({
  ...template,
  company: { ...template.company, name: "Other company" },
  roles: [{ ...template.roles[0], permissions: ["publish"] }],
});
const imported = { company_id: "new-company", goal_ids: {}, role_ids: {} };

function importControls() {
  return {
    draft: screen.getByRole("textbox", { name: "importJson" }),
    review: screen.getByRole("checkbox", { name: "permissionsReview" }),
    button: screen.getByRole("button", { name: "import" }),
  };
}

describe("CompanyTemplatePanel", () => {
  beforeEach(() => {
    api.importCompanyTemplate.mockReset().mockResolvedValue(imported);
  });

  it("requires permissions review and makes imported paused-role behavior clear", async () => {
    const { rerender } = render(<CompanyTemplatePanel companyId="source" />);
    const { draft, review, button } = importControls();
    expect(button).toBeDisabled();
    expect(screen.getByText("pausedRolesWarning")).toBeInTheDocument();
    fireEvent.change(draft, { target: { value: templateJson } });
    expect(button).toBeDisabled();
    fireEvent.click(review);
    rerender(<CompanyTemplatePanel companyId="other-source" />);
    expect(draft).toHaveValue(templateJson);
    expect(review).toBeChecked();
    fireEvent.click(button);
    expect(api.importCompanyTemplate).toHaveBeenCalledWith(template, true);
    expect(await screen.findByRole("status")).toHaveTextContent("pausedRolesWarning");
  });

  it.each([
    ["switching templates and permissions", [otherTemplateJson]],
    ["adding only whitespace", [`${templateJson}\n`]],
    ["restoring the reviewed text", [otherTemplateJson, templateJson]],
  ] as const)("requires a new review after %s", (_, edits) => {
    render(<CompanyTemplatePanel companyId="source" />);
    const { draft, review, button } = importControls();
    fireEvent.change(draft, { target: { value: templateJson } });
    fireEvent.click(review);
    expect(button).toBeEnabled();
    for (const value of edits) fireEvent.change(draft, { target: { value } });
    expect(review).not.toBeChecked();
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(api.importCompanyTemplate).not.toHaveBeenCalled();
  });

  it("cannot carry a review from an empty draft into a template", () => {
    render(<CompanyTemplatePanel companyId="source" />);
    const { draft, review, button } = importControls();
    fireEvent.click(review);
    expect(button).toBeDisabled();
    fireEvent.change(draft, { target: { value: templateJson } });
    expect(review).not.toBeChecked();
    expect(button).toBeDisabled();
  });

  it("renders an invalid JSON error for the reviewed draft", async () => {
    render(<CompanyTemplatePanel companyId="source" />);
    const { draft, review, button } = importControls();
    fireEvent.change(draft, { target: { value: "{" } });
    fireEvent.click(review);
    fireEvent.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent("JSON at position 1");
    expect(api.importCompanyTemplate).not.toHaveBeenCalled();
  });

  it("renders backend access denial and clears it when the draft changes", async () => {
    api.importCompanyTemplate.mockRejectedValueOnce(new Error("403 operator_scope_denied"));
    render(<CompanyTemplatePanel companyId="source" />);
    const { draft, review, button } = importControls();
    fireEvent.change(draft, { target: { value: templateJson } });
    fireEvent.click(review);
    fireEvent.click(button);
    expect(api.importCompanyTemplate).toHaveBeenCalledWith(template, true);
    expect(await screen.findByRole("alert")).toHaveTextContent("403 operator_scope_denied");
    fireEvent.change(draft, { target: { value: otherTemplateJson } });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("locks the draft during import and clears the result on the next edit", async () => {
    const pending = Promise.withResolvers<typeof imported>();
    api.importCompanyTemplate.mockReturnValueOnce(pending.promise);
    render(<CompanyTemplatePanel companyId="source" />);
    const { draft, review, button } = importControls();
    fireEvent.change(draft, { target: { value: templateJson } });
    fireEvent.click(review);
    fireEvent.click(button);
    expect(button).toBeDisabled();
    expect.soft(draft).toBeDisabled();
    expect.soft(review).toBeDisabled();
    pending.resolve(imported);
    expect(await screen.findByRole("status")).toBeInTheDocument();
    expect(draft).toBeEnabled();
    fireEvent.change(draft, { target: { value: otherTemplateJson } });
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});
