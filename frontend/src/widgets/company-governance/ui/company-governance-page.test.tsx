import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { CompanyKnowledgeRecord } from "@/features/company-knowledge";

import { CompanyGovernancePage } from "./company-governance-page";

const knowledgePath = "/api/operator/control-plane/knowledge";
const readerA = { company_id: "company-a", display_name: "Analyst", agent_id: "analyst-east", role_id: "reader-a" };
const readerB = { ...readerA, agent_id: "analyst-west", role_id: "reader-b" };
const recordA: CompanyKnowledgeRecord = {
  knowledge_id: "knowledge-a",
  company_id: "company-a",
  source_artifact_id: "artifact-a",
  source_company_id: "company-a",
  owner_actor_id: "operator-a",
  reader_role_ids: ["reader-a"],
  version: 1,
  retention_until: null,
  created_at: "2030-01-01T12:00:00Z",
  updated_at: "2030-01-01T12:00:00Z",
  deleted_at: null,
  deleted_by_actor_id: null,
};
const sourceUri = "https://example.test/artifact-a";

function readerRolesResponse(...agents: (typeof readerA)[]) {
  return Response.json({ agents, total: agents.length });
}

function loadReaderRoles() {
  fireEvent.click(screen.getByRole("button", { name: "loadReaderRoles" }));
}

function readResponse(knowledge = recordA) {
  return Response.json({
    knowledge,
    source_artifact: {
      artifact_id: knowledge.source_artifact_id,
      company_id: knowledge.company_id,
      uri: sourceUri,
      content_hash: null,
    },
  });
}

function readKnowledge(id: string) {
  fireEvent.change(screen.getByLabelText("knowledgeId"), { target: { value: id } });
  fireEvent.click(screen.getByRole("button", { name: "read" }));
}

describe("CompanyGovernancePage knowledge", () => {
  const fetchMock = vi.fn<typeof fetch>();

  beforeEach(() => {
    fetchMock.mockReset().mockImplementation(async () => Response.json({ detail: "Not found" }, { status: 404 }));
    vi.stubGlobal("fetch", fetchMock);
    render(<CompanyGovernancePage />);
    fireEvent.change(screen.getByLabelText("companyId"), { target: { value: "company-a" } });
  });

  afterEach(() => vi.unstubAllGlobals());

  it("loads scoped reader choices on request and creates with distinct selected and manual role IDs", async () => {
    const grantedRoles = ["manual-role", "reader-b", "second-manual-role"];
    fetchMock.mockResolvedValueOnce(readerRolesResponse(
      readerA,
      readerB,
      { ...readerA, company_id: "company-b", agent_id: "foreign-agent", role_id: "foreign-role" },
      { ...readerA, agent_id: "multi-agent", role_id: "role-one,role-two" },
    )).mockResolvedValueOnce(Response.json({ ...recordA, reader_role_ids: grantedRoles }));
    const roles = screen.getByRole("textbox", { name: "readerRoles" });
    fireEvent.change(screen.getByLabelText("sourceArtifact"), { target: { value: recordA.source_artifact_id } });
    fireEvent.change(roles, { target: { value: "manual-role" } });
    expect(fetchMock).not.toHaveBeenCalled();
    expect(screen.queryAllByRole("checkbox", { name: /Analyst/ })).toHaveLength(0);

    loadReaderRoles();

    const east = await screen.findByRole("checkbox", { name: /(?=.*Analyst)(?=.*analyst-east)(?=.*reader-a)/ });
    const west = screen.getByRole("checkbox", { name: /(?=.*Analyst)(?=.*analyst-west)(?=.*reader-b)/ });
    expect(screen.getAllByRole("checkbox", { name: /Analyst/ })).toHaveLength(2);
    expect(east).not.toBeChecked();
    expect(west).not.toBeChecked();
    expect(roles).toHaveValue("manual-role");
    fireEvent.click(east);
    fireEvent.click(west);
    fireEvent.click(east);
    expect(east).not.toBeChecked();
    expect(west).toBeChecked();
    const [url, options] = fetchMock.mock.calls[0]!;
    const request = new URL(String(url), "http://localhost");
    expect(request.pathname).toBe("/api/operator/control-plane/agents");
    expect(options?.method ?? "GET").toBe("GET");
    expect(request.searchParams.get("company_id")).toBe("company-a");
    expect(request.searchParams.get("limit")).toBe("500");

    const selectedIds = (roles as HTMLInputElement).value.split(",").map((id) => id.trim());
    expect(selectedIds.sort()).toEqual(["manual-role", "reader-b"]);
    fireEvent.change(roles, { target: { value: "manual-role, reader-b, second-manual-role, manual-role, reader-b" } });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "create" }));

    expect(await screen.findByText(recordA.knowledge_id)).toBeInTheDocument();
    expect(fetchMock).toHaveBeenLastCalledWith(knowledgePath, expect.objectContaining({ method: "POST" }));
    const payload = JSON.parse(String(fetchMock.mock.lastCall?.[1]?.body));
    expect(payload.company_id).toBe("company-a");
    expect(payload.reader_role_ids.sort()).toEqual(grantedRoles);
  });

  it("moves focus to retention on Escape from a reader choice", async () => {
    const user = userEvent.setup();
    const choices = Array.from({ length: 30 }, (_, index) => ({
      ...readerA, agent_id: `agent-${index}`, role_id: `reader-${index}`,
    }));
    fetchMock.mockResolvedValueOnce(readerRolesResponse(...choices));
    fireEvent.change(screen.getByLabelText("sourceArtifact"), { target: { value: recordA.source_artifact_id } });
    loadReaderRoles();
    const choice = await screen.findByRole("checkbox", { name: /reader-0$/ });
    const roles = screen.getByRole("textbox", { name: "readerRoles" });
    roles.focus();
    await user.keyboard("manual-role, unlisted-role");
    await user.tab();
    await user.tab();
    expect(choice).toHaveFocus();
    await user.keyboard("[Space]");
    expect(choice).toBeChecked();

    await user.keyboard("{Escape}");

    expect(screen.getByLabelText("retention")).toHaveFocus();
    expect(roles).toHaveValue("manual-role, unlisted-role, reader-0");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("enforces the 100 distinct reader role limit across loaded choices and knowledge actions", async () => {
    const roleIds = Array.from({ length: 101 }, (_, index) => `reader-${index}`);
    const choices = [0, 1, 100].map((index) => ({
      ...readerA, agent_id: `agent-${index}`, role_id: roleIds[index],
    }));
    const original = { ...recordA, reader_role_ids: roleIds.slice(0, 100), version: 7 };
    const revised = { ...original, reader_role_ids: roleIds.slice(1), version: 8 };
    fetchMock.mockResolvedValueOnce(readResponse(original))
      .mockResolvedValueOnce(readerRolesResponse(...choices))
      .mockResolvedValueOnce(Response.json(revised));
    readKnowledge(original.knowledge_id);
    await screen.findByText(original.knowledge_id);
    loadReaderRoles();
    const removable = await screen.findByRole("checkbox", { name: /reader-0$/ });
    const unchecked = screen.getByRole("checkbox", { name: /reader-100$/ });
    const roles = screen.getByRole("textbox", { name: "readerRoles" });
    const create = screen.getByRole("button", { name: "create" });
    const revise = screen.getByRole("button", { name: "reviseAccess" });

    const user = userEvent.setup();
    removable.focus();
    await user.keyboard("[Space]");
    expect(roles).toHaveValue(roleIds.slice(1, 100).join(", "));
    expect(removable).not.toBeChecked();
    expect(removable).toBeEnabled();
    expect(removable).toHaveFocus();

    fireEvent.change(roles, { target: { value: `${roleIds.slice(0, 100).join(", ")}, reader-0, reader-1` } });
    expect(roles).toHaveValue(`${roleIds.slice(0, 100).join(", ")}, reader-0, reader-1`);
    expect(removable).toBeChecked();
    expect(removable).toBeEnabled();
    expect(unchecked).toBeDisabled();
    expect(create).toBeEnabled();
    expect(revise).toBeEnabled();

    fireEvent.change(roles, { target: { value: roleIds.join(", ") } });
    expect(roles).toHaveValue(roleIds.join(", "));
    expect(create).toBeDisabled();
    expect(revise).toBeDisabled();
    expect(screen.getByRole("alert")).toHaveTextContent("readerRoleLimitExceeded");

    removable.focus();
    await user.keyboard("[Space]");
    expect(removable).not.toBeChecked();
    expect(removable).toBeDisabled();
    expect(roles).toHaveFocus();
    fireEvent.click(screen.getByRole("checkbox", { name: /reader-1$/ }));
    expect(roles).toHaveValue(roleIds.slice(2).join(", "));
    expect(removable).toBeEnabled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(create).toBeEnabled();
    expect(revise).toBeEnabled();

    fireEvent.change(roles, { target: { value: original.reader_role_ids.join(", ") } });
    fireEvent.click(removable);
    expect(unchecked).toBeEnabled();
    fireEvent.click(unchecked);
    expect(roles).toHaveValue(revised.reader_role_ids.join(", "));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    fireEvent.click(revise);

    expect(await within(screen.getByLabelText("record")).findByText("8")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenLastCalledWith(
      `${knowledgePath}/${original.knowledge_id}/publish`,
      expect.objectContaining({ method: "POST" }),
    );
    const payload = JSON.parse(String(fetchMock.mock.lastCall?.[1]?.body));
    expect(payload.expected_version).toBe(7);
    expect(payload.reader_role_ids).toEqual(revised.reader_role_ids);
  });

  it("preserves unlisted reader IDs and the reviewed version when revising access", async () => {
    const original = { ...recordA, reader_role_ids: ["reader-a", "unlisted-role"], version: 7 };
    const revised = { ...original, reader_role_ids: ["unlisted-role", "reader-b"], version: 8 };
    fetchMock.mockResolvedValueOnce(readResponse(original))
      .mockResolvedValueOnce(readerRolesResponse(readerA, readerB))
      .mockResolvedValueOnce(Response.json(revised));
    readKnowledge(original.knowledge_id);
    await screen.findByText(original.knowledge_id);
    loadReaderRoles();

    const existing = await screen.findByRole("checkbox", { name: /reader-a/ });
    expect(existing).toBeChecked();
    fireEvent.click(existing);
    fireEvent.click(screen.getByRole("checkbox", { name: /reader-b/ }));
    fireEvent.click(screen.getByRole("button", { name: "reviseAccess" }));

    expect(await within(screen.getByLabelText("record")).findByText("8")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenLastCalledWith(
      `${knowledgePath}/${original.knowledge_id}/publish`,
      expect.objectContaining({ method: "POST" }),
    );
    const payload = JSON.parse(String(fetchMock.mock.lastCall?.[1]?.body));
    expect(payload).toMatchObject({
      company_id: "company-a",
      expected_version: 7,
    });
    expect(payload.reader_role_ids.sort()).toEqual(["reader-b", "unlisted-role"]);
  });

  it("ignores a late reader lookup after an explicit lookup for the new company", async () => {
    const pending = Promise.withResolvers<Response>();
    fetchMock.mockReturnValueOnce(pending.promise)
      .mockResolvedValueOnce(readerRolesResponse({ ...readerB, company_id: "company-b" }));
    loadReaderRoles();
    fireEvent.change(screen.getByLabelText("companyId"), { target: { value: "company-b" } });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const roles = screen.getByRole("textbox", { name: "readerRoles" });
    fireEvent.change(roles, { target: { value: "manual-company-b" } });
    loadReaderRoles();
    await screen.findByRole("checkbox", { name: /reader-b/ });
    const request = new URL(String(fetchMock.mock.lastCall?.[0]), "http://localhost");
    expect(request.searchParams.get("company_id")).toBe("company-b");

    await act(async () => pending.resolve(readerRolesResponse(readerA)));

    expect(screen.getAllByRole("checkbox", { name: /Analyst/ })).toEqual([screen.getByRole("checkbox", { name: /reader-b/ })]);
    expect(roles).toHaveValue("manual-company-b");
  });

  it("preserves manual creation when the reader lookup is unavailable", async () => {
    fetchMock.mockResolvedValueOnce(Response.json({ detail: "Not found" }, { status: 404 }))
      .mockResolvedValueOnce(Response.json({ ...recordA, reader_role_ids: ["manual-role"] }));
    fireEvent.change(screen.getByLabelText("sourceArtifact"), { target: { value: recordA.source_artifact_id } });
    fireEvent.change(screen.getByRole("textbox", { name: "readerRoles" }), { target: { value: "manual-role" } });

    await act(async () => loadReaderRoles());

    expect(screen.getByRole("textbox", { name: "readerRoles" })).toHaveValue("manual-role");
    expect(screen.queryAllByRole("checkbox", { name: /Analyst/ })).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "create" }));
    expect(await screen.findByText(recordA.knowledge_id)).toBeInTheDocument();
    expect(fetchMock).toHaveBeenLastCalledWith(knowledgePath, expect.objectContaining({ method: "POST" }));
    expect(JSON.parse(String(fetchMock.mock.lastCall?.[1]?.body))).toMatchObject({
      company_id: "company-a",
      source_artifact_id: recordA.source_artifact_id,
      reader_role_ids: ["manual-role"],
    });
  });

  it("marks a 500-row reader lookup as partial and keeps the returned choices usable", async () => {
    const foreignRoles = Array.from({ length: 499 }, (_, index) => ({
      ...readerB, company_id: "company-b", agent_id: `agent-${index}`, role_id: `foreign-${index}`,
    }));
    fetchMock.mockResolvedValueOnce(readerRolesResponse(readerA, ...foreignRoles));
    loadReaderRoles();

    expect(await screen.findByText("readerRolesPartial")).toBeInTheDocument();
    const choice = screen.getByRole("checkbox", { name: /reader-a/ });
    fireEvent.click(choice);
    expect(choice).toBeChecked();
    expect(screen.getByRole("textbox", { name: "readerRoles" })).toHaveValue("reader-a");
  });

  it("requires a fresh deletion review and clears the old source link after creating another record", async () => {
    const recordB = { ...recordA, knowledge_id: "knowledge-b", source_artifact_id: "artifact-b" };
    fetchMock.mockResolvedValueOnce(readResponse()).mockResolvedValueOnce(Response.json(recordB));
    readKnowledge(recordA.knowledge_id);
    expect(await screen.findByRole("link", { name: "openSourceArtifact" })).toHaveAttribute("href", sourceUri);
    fireEvent.click(screen.getByRole("checkbox", { name: "deleteReview" }));
    expect(screen.getByRole("button", { name: "delete" })).toBeEnabled();

    fireEvent.change(screen.getByLabelText("sourceArtifact"), { target: { value: recordB.source_artifact_id } });
    expect(screen.queryByLabelText("record")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "openSourceArtifact" })).not.toBeInTheDocument();
    expect(screen.getByLabelText("readerRoles")).toHaveValue("");
    fireEvent.click(screen.getByRole("button", { name: "create" }));

    expect(await screen.findByText(recordB.knowledge_id)).toBeInTheDocument();
    expect(fetchMock).toHaveBeenLastCalledWith(knowledgePath, expect.objectContaining({
      method: "POST",
    }));
    expect(JSON.parse(String(fetchMock.mock.lastCall?.[1]?.body))).toMatchObject({
      company_id: "company-a",
      source_artifact_id: "artifact-b",
    });
    expect.soft(screen.getByRole("checkbox", { name: "deleteReview" })).not.toBeChecked();
    expect.soft(screen.getByRole("button", { name: "delete" })).toBeDisabled();
    expect.soft(screen.queryByRole("link", { name: "openSourceArtifact" })).not.toBeInTheDocument();
  });

  it("requires a fresh deletion review after revising the record version", async () => {
    const revised = { ...recordA, version: 2, reader_role_ids: ["reader-b"] };
    fetchMock.mockResolvedValueOnce(readResponse()).mockResolvedValueOnce(Response.json(revised));
    readKnowledge(recordA.knowledge_id);
    await screen.findByText(recordA.knowledge_id);
    fireEvent.click(screen.getByRole("checkbox", { name: "deleteReview" }));
    expect(screen.getByRole("button", { name: "delete" })).toBeEnabled();

    fireEvent.change(screen.getByLabelText("readerRoles"), { target: { value: "reader-b" } });
    fireEvent.click(screen.getByRole("button", { name: "reviseAccess" }));

    expect(await within(screen.getByLabelText("record")).findByText("2")).toBeInTheDocument();
    expect.soft(screen.getByRole("checkbox", { name: "deleteReview" })).not.toBeChecked();
    expect.soft(screen.getByRole("button", { name: "delete" })).toBeDisabled();
  });

  it("clears the previous company state and ignores its pending read", async () => {
    const pending = Promise.withResolvers<Response>();
    const original = { ...recordA, retention_until: "2030-12-01T12:00:00Z" };
    const delayed = { ...original, knowledge_id: "knowledge-delayed" };
    fetchMock.mockResolvedValueOnce(readResponse(original)).mockReturnValueOnce(pending.promise);
    readKnowledge(original.knowledge_id);
    expect(await screen.findByRole("link", { name: "openSourceArtifact" })).toHaveAttribute("href", sourceUri);
    fireEvent.click(screen.getByRole("checkbox", { name: "deleteReview" }));
    readKnowledge(delayed.knowledge_id);
    expect(fetchMock).toHaveBeenLastCalledWith(
      `${knowledgePath}/${delayed.knowledge_id}?company_id=company-a`,
      expect.any(Object),
    );

    fireEvent.change(screen.getByLabelText("companyId"), { target: { value: "company-b" } });
    expect.soft(screen.queryByText(original.knowledge_id)).not.toBeInTheDocument();
    expect.soft(screen.queryByRole("checkbox", { name: "deleteReview" })).not.toBeInTheDocument();
    expect.soft(screen.queryByRole("link", { name: "openSourceArtifact" })).not.toBeInTheDocument();
    for (const label of ["knowledgeId", "sourceArtifact", "readerRoles", "retention"]) {
      expect.soft(screen.getByLabelText(label)).toHaveValue("");
    }

    await act(async () => pending.resolve(readResponse(delayed)));
    expect.soft(screen.queryByText(delayed.knowledge_id)).not.toBeInTheDocument();
    expect.soft(screen.queryByRole("checkbox", { name: "deleteReview" })).not.toBeInTheDocument();
    expect.soft(screen.queryByRole("link", { name: "openSourceArtifact" })).not.toBeInTheDocument();
    for (const label of ["knowledgeId", "sourceArtifact", "readerRoles", "retention"]) {
      expect.soft(screen.getByLabelText(label)).toHaveValue("");
    }
  });

  it("deletes only the reviewed version and clears the deleted record", async () => {
    fetchMock.mockResolvedValueOnce(readResponse()).mockResolvedValueOnce(Response.json({ version: 1 }));
    readKnowledge(recordA.knowledge_id);
    await screen.findByText(recordA.knowledge_id);
    fireEvent.click(screen.getByRole("checkbox", { name: "deleteReview" }));
    fireEvent.click(screen.getByRole("button", { name: "delete" }));
    await waitFor(() => expect(screen.queryByLabelText("record")).not.toBeInTheDocument());
    const [url, options] = fetchMock.mock.lastCall!;
    const request = new URL(String(url), "http://localhost");
    expect(request.pathname).toBe(`${knowledgePath}/${recordA.knowledge_id}`);
    expect(options?.method).toBe("DELETE");
    expect(request.searchParams.get("company_id")).toBe("company-a");
    expect(request.searchParams.get("expected_version")).toBe("1");
    for (const label of ["knowledgeId", "sourceArtifact", "readerRoles", "retention"]) {
      expect(screen.getByLabelText(label)).toHaveValue("");
    }
  });

  it.each(["delete", "reviseAccess"])("requires a fresh read after a %s version conflict", async (action) => {
    fetchMock.mockResolvedValueOnce(readResponse())
      .mockResolvedValueOnce(Response.json({ detail: "knowledge_version_conflict" }, { status: 409 }))
      .mockResolvedValueOnce(readResponse({ ...recordA, version: 2 }));
    readKnowledge(recordA.knowledge_id);
    await screen.findByText(recordA.knowledge_id);
    fireEvent.click(screen.getByRole("checkbox", { name: "deleteReview" }));
    fireEvent.click(screen.getByRole("button", { name: action }));
    expect(await screen.findByRole("alert")).toHaveTextContent("knowledge_version_conflict");
    expect(screen.queryByLabelText("record")).not.toBeInTheDocument();
    expect(screen.getByLabelText("knowledgeId")).toHaveValue(recordA.knowledge_id);
    fireEvent.click(screen.getByRole("button", { name: "read" }));
    expect(await screen.findByRole("checkbox", { name: "deleteReview" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "delete" })).toBeDisabled();
  });

  it.each([
    "2030-03-31T01:15:42.123456Z",
    "2030-10-27T02:15:42.123456+01:00",
  ])("preserves the original retention timestamp %s when only reader roles change", async (retentionUntil) => {
    const original = { ...recordA, retention_until: retentionUntil };
    const revised = { ...original, version: 2, reader_role_ids: ["reader-b"] };
    fetchMock.mockResolvedValueOnce(readResponse(original)).mockResolvedValueOnce(Response.json(revised));
    readKnowledge(original.knowledge_id);
    await screen.findByText(original.knowledge_id);

    const local = new Date(retentionUntil);
    const date = local.toLocaleDateString("sv-SE");
    const time = local.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
    expect(screen.getByLabelText("retention")).toHaveValue(`${date}T${time}`);
    fireEvent.change(screen.getByLabelText("readerRoles"), { target: { value: "reader-b" } });
    fireEvent.click(screen.getByRole("button", { name: "reviseAccess" }));

    expect(await within(screen.getByLabelText("record")).findByText("2")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenLastCalledWith(
      `${knowledgePath}/${original.knowledge_id}/publish`,
      expect.objectContaining({ method: "POST" }),
    );
    expect(JSON.parse(String(fetchMock.mock.lastCall?.[1]?.body))).toEqual({
      company_id: "company-a",
      source_artifact_id: "artifact-a",
      reader_role_ids: ["reader-b"],
      retention_until: retentionUntil,
      expected_version: 1,
    });
  });
});
