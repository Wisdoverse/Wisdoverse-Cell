import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import {
  AGENT_REGISTRY,
  updateAgentPromptConfig,
  useAgentPromptConfig,
  type AgentPromptConfig,
} from "@/entities/agent";
import { AgentConfig } from "./agent-config";

vi.mock("@/entities/agent", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/entities/agent")>(),
  updateAgentPromptConfig: vi.fn(),
  useAgentPromptConfig: vi.fn(),
}));

it("shows operator and runtime entries with known labels and readable fallbacks", () => {
  vi.mocked(useAgentPromptConfig).mockReturnValue({
    data: undefined, error: undefined, isLoading: false, isValidating: false, mutate: vi.fn(),
  });
  const { container } = render(<AgentConfig agentMeta={{
    ...AGENT_REGISTRY["requirement-manager"],
    adapterType: "external_http",
    capabilities: ["review-draft"],
    contextSources: ["control_plane", "private-source"],
    subscribedEvents: ["draft.created"],
    publishedEvents: ["draft.reviewed"],
    customWidgets: ["rm-ingest", "review-widget"],
    upstream: ["requirement-manager", "queue_worker"],
    downstream: ["next-agent"],
    tabs: ["config", "events"],
  }} />);

  const [operator, advanced] = container.querySelectorAll("dl");
  for (const [list, entries] of [
    [operator, [
      ["domain", ["domainLabels.product"]],
      ["agentKind", ["agentKinds.business_runtime_agent"]],
      ["interactionMode", ["interactionModes.internal"]],
      ["role", ["agentRoles.requirement-agent"]],
      ["titleField", ["Requirement Manager Agent"]],
      ["capabilities", ["review-draft"]],
      ["contextSources", ["contextSourceLabels.controlPlane", "Private Source"]],
      ["approvalTypes", ["approvalTypeLabels.technical"]],
      ["upstream", ["Requirement Manager", "Queue Worker"]],
      ["downstream", ["Next Agent"]],
    ]],
    [advanced, [
      ["agentId", ["requirement-manager"]],
      ["adapterType", ["adapterTypeLabels.http"]],
      ["subscribedEvents", ["draft.created"]],
      ["publishedEvents", ["draft.reviewed"]],
      ["tabs", ["tabLabels.config", "tabLabels.events"]],
      ["widgets", ["widgetLabels.ingest", "Review Widget"]],
    ]],
  ] as const) {
    expect(Array.from(list.querySelectorAll("dt"), (term) => term.textContent))
      .toEqual(entries.map(([label]) => label));
    const descriptions = list.querySelectorAll("dd");
    entries.forEach(([, values], index) => {
      const badges = descriptions[index].querySelectorAll('[data-slot="badge"]');
      expect(badges.length
        ? Array.from(badges, (badge) => badge.textContent)
        : [descriptions[index].textContent]).toEqual(values);
    });
  }
  expect(screen.getByText("Review Widget")).toHaveAttribute("data-variant", "outline");
  expect(screen.getByText("Private Source")).toHaveAttribute("data-variant", "secondary");
});

it("omits empty optional rows and shows the remaining empty states", () => {
  vi.mocked(useAgentPromptConfig).mockReturnValue({
    data: undefined, error: undefined, isLoading: false, isValidating: false, mutate: vi.fn(),
  });
  const { container } = render(<AgentConfig agentMeta={{
    ...AGENT_REGISTRY["requirement-manager"],
    agentKind: undefined,
    interactionMode: undefined,
    role: "custom_role",
    title: "",
    capabilities: [],
    contextSources: [],
    approvalTypes: [],
    adapterType: "external_runner",
    subscribedEvents: [],
    publishedEvents: [],
    customWidgets: [],
    tabs: [],
  }} />);

  expect(Array.from(container.querySelectorAll("dt"), (term) => term.textContent)).toEqual([
    "domain", "role", "approvalTypes", "upstream", "downstream", "agentId", "adapterType", "tabs", "widgets",
  ]);
  expect(screen.getByText("Custom Role")).toBeInTheDocument();
  expect(screen.getByText("External Runner")).toBeInTheDocument();
  expect(screen.getAllByText("--")).toHaveLength(2);
  expect(screen.getAllByText("noConnections")).toHaveLength(2);
  expect(screen.getByText("tabs").nextElementSibling?.firstChild).toBeEmptyDOMElement();
});

it.each([
  { localPrompt: "Unsaved prompt", refreshedPrompt: "Updated prompt", dirty: true },
  { localPrompt: "", refreshedPrompt: "", dirty: false },
  { localPrompt: "", refreshedPrompt: "Remote prompt", dirty: true },
  { localPrompt: "Local prompt", refreshedPrompt: "", dirty: true },
  { localPrompt: "Converged prompt", refreshedPrompt: "Converged prompt", dirty: false },
])("keeps local prompt $localPrompt when refreshed to $refreshedPrompt", async ({
  localPrompt,
  refreshedPrompt,
  dirty,
}) => {
  const user = userEvent.setup();
  vi.mocked(updateAgentPromptConfig).mockClear();
  const saved: AgentPromptConfig = {
    company_id: "cmp_wisdoverse_cell",
    agent_id: "requirement-manager",
    system_prompt: "Original prompt",
    updated_by: null,
    metadata: {},
    created_at: null,
    updated_at: null,
  };
  const query = {
    data: saved,
    error: undefined,
    isLoading: false,
    isValidating: false,
    mutate: vi.fn(),
  };
  vi.mocked(useAgentPromptConfig).mockReturnValue(query);
  const meta = AGENT_REGISTRY["requirement-manager"];
  const { rerender } = render(<AgentConfig agentMeta={meta} />);
  expect(screen.getByLabelText("systemPrompt")).toHaveValue("Original prompt");
  expect(screen.getByRole("button", { name: "promptSave" })).toBeDisabled();

  await user.clear(screen.getByLabelText("systemPrompt"));
  if (localPrompt) await user.type(screen.getByLabelText("systemPrompt"), localPrompt);
  vi.mocked(useAgentPromptConfig).mockReturnValue({
    ...query,
    data: { ...saved, system_prompt: refreshedPrompt },
  });
  rerender(<AgentConfig agentMeta={meta} />);
  expect(screen.getByLabelText("systemPrompt")).toHaveValue(localPrompt);
  expect(screen.getByRole("button", { name: "promptSave" })).toHaveProperty("disabled", !dirty);
  expect(screen.getByRole("button", { name: "promptReset" })).toHaveProperty("disabled", !dirty);
  if (dirty) {
    await user.click(screen.getByRole("button", { name: "promptReset" }));
    expect(screen.getByLabelText("systemPrompt")).toHaveValue(refreshedPrompt);
    expect(screen.getByRole("button", { name: "promptSave" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "promptReset" })).toBeDisabled();
  }
  expect(updateAgentPromptConfig).not.toHaveBeenCalled();
});
