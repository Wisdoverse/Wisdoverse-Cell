import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent, { PointerEventsCheckLevel } from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import type { ControlPlaneAgentDefinition } from "@/entities/agent";
import { AgentEditDialog } from "./agent-definition-dialog";

beforeAll(() => {
  Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? (() => {});
  Element.prototype.hasPointerCapture = Element.prototype.hasPointerCapture ?? (() => false);
  Element.prototype.releasePointerCapture = Element.prototype.releasePointerCapture ?? (() => {});
});

afterEach(() => vi.unstubAllGlobals());

const userOptions = { delay: null, skipHover: true, pointerEventsCheck: PointerEventsCheckLevel.Never };

const agent: ControlPlaneAgentDefinition = {
  role_id: "role_cto",
  company_id: "default",
  agent_id: "cto",
  display_name: "CTO",
  agent_kind: "organization_role",
  interaction_mode: "routed",
  role: "cto",
  title: "Chief Technology Officer",
  domain: "engineering",
  reports_to_agent_id: null,
  adapter_type: "http",
  adapter_config: {
    base_url: "https://agents.internal",
    path: "/cto/request",
  },
  context_sources: ["control_plane"],
  capabilities: ["architecture"],
  responsibilities: ["own technical strategy"],
  subscribed_events: ["work_item.created"],
  published_events: ["architecture.decision-proposed"],
  permissions: [],
  budget_policy_id: null,
  escalation_policy: {},
  status: "active",
  created_by: "seed",
  metadata: {},
  created_at: "2026-05-08T00:00:00Z",
  updated_at: "2026-05-08T00:00:00Z",
};

const governedAgent: ControlPlaneAgentDefinition = {
  ...agent,
  company_id: "cmp_review",
  status: "paused",
  adapter_type: "process",
  adapter_config: {
    command: ["review", "path with spaces"],
    cwd: "/work/agents",
    contract_version: "1.0",
    heartbeat_enabled: true,
    heartbeat_interval_seconds: "600",
    max_cost_usd: "0.01",
    adapter_options: { modes: ["review", "summarize"] },
  },
  permissions: ["work.execute", "adapter:process", "tool:wakeup"],
  budget_policy_id: "budget_review",
  escalation_policy: { approval_required: true, reviewer: "operator" },
};

describe("AgentEditDialog", () => {
  it("discards edits and loads the latest definition when reopened", async () => {
    const user = userEvent.setup(userOptions);
    const { rerender } = render(<AgentEditDialog agent={agent} availableAgents={[]} />);

    await user.click(screen.getByRole("button", { name: "editAgent" }));
    fireEvent.change(screen.getByLabelText("capabilities"), { target: { value: "Unsaved capability" } });
    await user.click(screen.getByRole("button", { name: "showAdvanced" }));
    await user.click(screen.getByRole("button", { name: "cancel" }));

    rerender(
      <AgentEditDialog
        agent={{ ...agent, capabilities: ["Updated capability"] }}
        availableAgents={[]}
      />,
    );
    await user.click(screen.getByRole("button", { name: "editAgent" }));

    expect(screen.getByLabelText("capabilities")).toHaveValue("Updated capability");
    expect(screen.getByRole("button", { name: "showAdvanced" })).toBeInTheDocument();
    expect(screen.queryByLabelText("agentId")).not.toBeInTheDocument();
  });

  it("opens with the current control-plane agent definition", async () => {
    const user = userEvent.setup(userOptions);

    render(
      <AgentEditDialog
        agent={agent}
        availableAgents={[
          {
            id: "ceo",
            name: "CEO",
            shortName: "CEO",
            domain: "business",
            icon: "Bot",
            description: "Chief Executive Officer",
            tabs: ["overview", "config"],
            upstream: [],
            downstream: ["cto"],
          },
        ]}
      />,
    );

    await user.click(screen.getByRole("button", { name: "editAgent" }));
    expect(screen.getByText("operatorBasics")).toBeInTheDocument();
    expect(screen.getByLabelText("capabilities")).toHaveValue("architecture");
    expect(screen.getByRole("combobox", { name: "role" })).toHaveTextContent("agentRoles.cto");
    expect(screen.queryByLabelText("customRoleValue")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "showAdvanced" }));

    expect(screen.getByLabelText("agentName")).toHaveValue("CTO");
    expect(screen.getByLabelText("agentId")).toHaveValue("cto");
    expect(screen.getByLabelText("agentId")).toBeDisabled();
    expect(screen.getByLabelText("titleField")).toHaveValue("Chief Technology Officer");
    expect(screen.getByLabelText("baseUrl")).toHaveValue("https://agents.internal");
    expect(document.getElementById("agent-execution-permissions")).toHaveValue("");
    expect(document.getElementById("agent-execution-max-cost")).toBeRequired();
    expect(screen.getByText("budgetRequirement")).toBeInTheDocument();
  });

  it("keeps edit field IDs and submits changed text", async () => {
    const currentAgent = {
      ...agent,
      adapter_config: { ...agent.adapter_config, prompt_template: "Original technical prompt" },
    };
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json(currentAgent));
    vi.stubGlobal("fetch", fetchMock);
    const onUpdated = vi.fn();
    render(<AgentEditDialog agent={currentAgent} availableAgents={[]} onUpdated={onUpdated} />);

    fireEvent.click(screen.getByText("editAgent", { selector: "button" }));
    fireEvent.click(screen.getByText("showAdvanced", { selector: "button" }));
    for (const [label, id, initial, value] of [
      ["capabilities", "capabilities", "architecture"],
      ["responsibilities", "responsibilities", "own technical strategy"],
      ["contextSources", "context", "control_plane"],
      ["subscribedEvents", "subscribed", "work_item.created", "plan.proposed"],
      ["publishedEvents", "published", "architecture.decision-proposed", "plan.reviewed"],
      ["promptTemplate", "prompt-template", "Original technical prompt"],
    ]) {
      const fieldId = `edit-agent-${id}`;
      const field = document.getElementById(fieldId)!;
      expect(field).toBeInTheDocument();
      expect(document.querySelector(`label[for="${fieldId}"]`)).toHaveTextContent(label);
      expect(field).not.toHaveAttribute("rows");
      expect(field).toHaveClass("min-h-24");
      expect(field).toHaveValue(initial);
      if (value) fireEvent.change(field, { target: { value } });
    }
    expect(document.getElementById("edit-agent-context")).not.toHaveAttribute("placeholder");
    expect(document.getElementById("edit-agent-prompt-template")).toHaveClass("font-mono");
    fireEvent.change(screen.getByLabelText("maxCostLabel"), { target: { value: "0" } });

    await act(async () => { fireEvent.click(screen.getByText("saveAgent", { selector: "button" })); });

    expect(fetchMock).toHaveBeenCalledOnce();
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
      subscribed_events: ["plan.proposed"],
      published_events: ["plan.reviewed"],
      adapter_config: { ...agent.adapter_config, prompt_template: "Original technical prompt", max_cost_usd: 0 },
    });
    expect(onUpdated).toHaveBeenCalledExactlyOnceWith(currentAgent);
  });

  it("shows built-in runtime agent roles as selectable labels", async () => {
    const user = userEvent.setup(userOptions);

    render(
      <AgentEditDialog
        agent={{
          ...agent,
          role_id: "role_pjm",
          agent_id: "pjm-agent",
          display_name: "PJM Agent",
          agent_kind: "business_runtime_agent",
          interaction_mode: "internal",
          role: "project-management-agent",
          title: "Project Management Agent",
          domain: "product",
        }}
        availableAgents={[]}
      />,
    );

    await user.click(screen.getByRole("button", { name: "editAgent" }));

    const roleSelect = screen.getByRole("combobox", { name: "role" });
    expect(roleSelect).toHaveTextContent("agentRoles.project-management-agent");

    await user.click(roleSelect);
    expect(
      await screen.findByRole("option", {
        name: "agentRoles.project-management-agent",
      }),
    ).toBeInTheDocument();
  });

  it.each([
    { role: "qa", currentTitle: "", title: "QA", domain: "quality" },
    { role: "chat-agent", currentTitle: "Chat Lead", title: "Chat Lead", domain: "operations" },
  ])("switches from a saved custom role to $role", async ({ role, currentTitle, title, domain }) => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json(agent));
    vi.stubGlobal("fetch", fetchMock);
    render(<AgentEditDialog agent={{ ...agent, role: "qa-lead", title: currentTitle }} availableAgents={[]} />);

    fireEvent.click(screen.getByText("editAgent"));
    expect(screen.getByLabelText("customRoleValue")).toHaveValue("qa-lead");
    fireEvent.keyDown(screen.getByLabelText("role"), { key: "Enter" });
    const option = screen.getByRole("option", { name: `agentRoles.${role}` });
    fireEvent.keyDown(option, { key: "Enter" });
    expect(screen.queryByLabelText("customRoleValue")).not.toBeInTheDocument();
    expect(screen.getByLabelText("titleField")).toHaveValue(title);
    expect(screen.getByLabelText("domain")).toHaveTextContent(`domainLabels.${domain}`);
    const saveButton = screen.getByText("saveAgent");
    await act(async () => { fireEvent.click(saveButton); });

    expect(fetchMock).toHaveBeenCalledOnce();
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({ role, title, domain });
  });

  it("edits the seeded Chat agent with its direct runtime settings", async () => {
    const chatAgent: ControlPlaneAgentDefinition = {
      ...agent,
      role_id: "role_chat",
      agent_id: "chat-agent",
      display_name: "Chat Agent",
      agent_kind: "business_runtime_agent",
      interaction_mode: "direct",
      role: "chat-agent",
      title: "Chat Runtime Agent",
      domain: "operations",
      adapter_type: "builtin",
      adapter_config: {
        execution_mode: "runtime_module",
        managed_by: "control_plane",
        package_path: "agents.chat_agent",
        runtime_boundary: "root_agent",
      },
      context_sources: ["feishu", "control_plane"],
      metadata: { seeded: true, seed_source: "core_runtime_modules" },
    };
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json(chatAgent));
    vi.stubGlobal("fetch", fetchMock);
    render(<AgentEditDialog agent={chatAgent} availableAgents={[]} />);

    fireEvent.click(screen.getByRole("button", { name: "editAgent" }));
    expect(screen.getByRole("combobox", { name: "role" })).toHaveTextContent("agentRoles.chat-agent");
    expect(screen.queryByLabelText("customRoleValue")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("titleField"), { target: { value: "Chat Operator" } });
    const saveButton = screen.getByRole("button", { name: "saveAgent" });
    await act(async () => { fireEvent.click(saveButton); });

    expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
      "/api/operator/control-plane/agents/chat-agent",
      expect.objectContaining({ method: "PUT" }),
    );
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(body).toMatchObject({
      agent_id: chatAgent.agent_id,
      company_id: chatAgent.company_id,
      agent_kind: chatAgent.agent_kind,
      interaction_mode: chatAgent.interaction_mode,
      role: chatAgent.role,
      title: "Chat Operator",
      domain: chatAgent.domain,
      adapter_type: chatAgent.adapter_type,
      metadata: chatAgent.metadata,
      expected_updated_at: chatAgent.updated_at,
    });
    expect(body.adapter_config).toEqual(chatAgent.adapter_config);
  });

  it("preserves the custom role, adapter configuration, and approval intent on an unrelated edit", async () => {
    const user = userEvent.setup(userOptions);
    const customAgent = { ...governedAgent, role: "qa-lead" };
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json(customAgent));
    vi.stubGlobal("fetch", fetchMock);
    render(<AgentEditDialog agent={customAgent} availableAgents={[]} />);

    await user.click(screen.getByRole("button", { name: "editAgent" }));
    expect(screen.getByLabelText("customRoleValue")).toHaveValue(customAgent.role);
    fireEvent.change(screen.getByLabelText("capabilities"), { target: { value: "review architecture" } });
    await user.click(screen.getByRole("button", { name: "saveAgent" }));

    expect(fetchMock).toHaveBeenCalledOnce();
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(body).toMatchObject({
      role: customAgent.role,
      capabilities: ["review architecture"],
      company_id: governedAgent.company_id,
      permissions: governedAgent.permissions,
      budget_policy_id: governedAgent.budget_policy_id,
      expected_updated_at: governedAgent.updated_at,
    });
    expect(body.adapter_config).toEqual(governedAgent.adapter_config);
    expect(body.escalation_policy).toEqual(governedAgent.escalation_policy);
    expect(body).not.toHaveProperty("status");
  });

  it("applies explicit clears and policy changes while keeping the rest of the adapter configuration", async () => {
    const user = userEvent.setup(userOptions);
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json(governedAgent));
    vi.stubGlobal("fetch", fetchMock);
    render(<AgentEditDialog agent={governedAgent} availableAgents={[]} />);

    await user.click(screen.getByRole("button", { name: "editAgent" }));
    await user.click(screen.getByRole("button", { name: "showAdvanced" }));
    expect(screen.getByRole("spinbutton", { name: "heartbeatInterval" })).toHaveValue(600);
    await user.click(screen.getByRole("checkbox", { name: "heartbeatEnabled" }));
    await user.click(screen.getByRole("checkbox", { name: "approvalRequired" }));
    fireEvent.change(screen.getByLabelText("command"), { target: { value: "" } });
    fireEvent.change(screen.getByLabelText("workingDirectory"), { target: { value: "/opt/review" } });
    await user.click(screen.getByRole("button", { name: "saveAgent" }));

    expect(fetchMock).toHaveBeenCalledOnce();
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(body.adapter_config).toEqual({
      cwd: "/opt/review",
      heartbeat_enabled: false,
      heartbeat_interval_seconds: "600",
      contract_version: "1.0",
      max_cost_usd: "0.01",
      adapter_options: { modes: ["review", "summarize"] },
    });
    expect(body.escalation_policy).toEqual({ approval_required: false, reviewer: "operator" });
  }, 15_000);

  const savedHttpAgent: ControlPlaneAgentDefinition = {
    ...agent,
    adapter_config: {
      ...agent.adapter_config,
      max_cost_usd: "0.05",
      heartbeat_enabled: false,
      adapter_options: { retries: 2 },
    },
  };
  const httpDraft = { adapterType: "http", label: "baseUrl", value: "https://agents.internal" };
  const processDraft = { adapterType: "process", label: "command", value: "review --dry-run" };
  const editedPolicy = {
    max_cost_usd: 0.02,
    heartbeat_enabled: true,
    heartbeat_interval_seconds: 900,
  };

  it.each([
    {
      history: "process to HTTP",
      savedAgent: governedAgent,
      draft: httpDraft,
      expectedConfig: {
        base_url: "https://agents.internal",
        max_cost_usd: 0.01,
        heartbeat_enabled: true,
        heartbeat_interval_seconds: 600,
      },
    },
    {
      history: "HTTP to process",
      savedAgent: savedHttpAgent,
      draft: processDraft,
      editPolicy: true,
      expectedConfig: { command: "review --dry-run", ...editedPolicy },
    },
    {
      history: "process to HTTP to process",
      savedAgent: governedAgent,
      draft: httpDraft,
      editPolicy: true,
      clearOnReturn: { label: "workingDirectory", savedValue: "/work/agents" },
      expectedConfig: {
        command: ["review", "path with spaces"],
        contract_version: "1.0",
        adapter_options: { modes: ["review", "summarize"] },
        ...editedPolicy,
      },
    },
    {
      history: "HTTP to process to HTTP",
      savedAgent: savedHttpAgent,
      draft: processDraft,
      editPolicy: true,
      clearOnReturn: { label: "requestPath", savedValue: "/cto/request" },
      expectedConfig: {
        base_url: "https://agents.internal",
        adapter_options: { retries: 2 },
        ...editedPolicy,
      },
    },
  ])("starts with empty adapter-specific fields when switching adapter types ($history)", async ({
    savedAgent, draft, editPolicy, clearOnReturn, expectedConfig,
  }) => {
    const user = userEvent.setup(userOptions);
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json(savedAgent));
    vi.stubGlobal("fetch", fetchMock);
    render(<AgentEditDialog agent={savedAgent} availableAgents={[]} />);

    async function selectAdapter(adapterType: string) {
      await user.click(screen.getByRole("combobox", { name: "adapterType" }));
      await user.click(await screen.findByRole("option", { name: `adapterTypeOptions.${adapterType}` }));
    }

    await user.click(screen.getByRole("button", { name: "editAgent" }));
    await user.click(screen.getByRole("button", { name: "showAdvanced" }));
    if (editPolicy) {
      if (savedAgent.adapter_type === "http") {
        await user.click(screen.getByRole("checkbox", { name: "heartbeatEnabled" }));
      }
      fireEvent.change(screen.getByRole("spinbutton", { name: "heartbeatInterval" }), {
        target: { value: String(editedPolicy.heartbeat_interval_seconds) },
      });
      fireEvent.change(screen.getByRole("spinbutton", { name: "maxCostLabel" }), {
        target: { value: String(editedPolicy.max_cost_usd) },
      });
    }

    await selectAdapter(draft.adapterType);
    for (const label of ["command", "workingDirectory", "baseUrl", "requestPath"]) {
      expect(screen.getByLabelText(label)).toHaveValue("");
    }
    fireEvent.change(screen.getByLabelText(draft.label), { target: { value: draft.value } });

    if (clearOnReturn) {
      await selectAdapter(savedAgent.adapter_type);
      expect(screen.getByLabelText(draft.label)).toHaveValue("");
      const restoredField = screen.getByLabelText(clearOnReturn.label);
      expect(restoredField).toHaveValue(clearOnReturn.savedValue);
      fireEvent.change(restoredField, { target: { value: "" } });
    }
    await user.click(screen.getByRole("button", { name: "saveAgent" }));

    expect(fetchMock).toHaveBeenCalledOnce();
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(body.adapter_type).toBe(clearOnReturn ? savedAgent.adapter_type : draft.adapterType);
    expect(body.adapter_config).toEqual(expectedConfig);
    expect(body.permissions).toEqual(savedAgent.permissions);
    expect(body.budget_policy_id).toBe(savedAgent.budget_policy_id);
  }, 15_000);

  it("rejects a stale draft and reloads the current role before allowing another save", async () => {
    const user = userEvent.setup(userOptions);
    const currentAgent = {
      ...governedAgent,
      role: "q",
      updated_at: "2026-05-08T01:00:00Z",
      adapter_config: { ...governedAgent.adapter_config, heartbeat_enabled: false },
      permissions: ["work.execute"],
      budget_policy_id: "budget_revised",
      capabilities: ["current capability"],
    };
    const fetchMock = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ detail: "agent_role_changed" }, { status: 409 }))
      .mockResolvedValueOnce(Response.json(currentAgent))
      .mockResolvedValueOnce(Response.json(currentAgent));
    vi.stubGlobal("fetch", fetchMock);
    const { rerender } = render(<AgentEditDialog agent={governedAgent} availableAgents={[]} />);

    await user.click(screen.getByRole("button", { name: "editAgent" }));
    fireEvent.change(screen.getByLabelText("capabilities"), { target: { value: "Draft capability" } });
    rerender(<AgentEditDialog agent={currentAgent} availableAgents={[]} />);
    await user.click(screen.getByRole("button", { name: "saveAgent" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("agentUpdateConflict");
    expect(screen.getByRole("button", { name: "saveAgent" })).toBeDisabled();
    expect(screen.getByLabelText("capabilities")).toHaveValue("Draft capability");
    expect(screen.queryByLabelText("customRoleValue")).not.toBeInTheDocument();
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body)).expected_updated_at).toBe(governedAgent.updated_at);

    await user.click(screen.getByRole("button", { name: "reloadAgent" }));
    expect(fetchMock.mock.calls[1][0]).toBe("/api/operator/control-plane/agents/cto?company_id=cmp_review");
    expect(screen.getByLabelText("capabilities")).toHaveValue("current capability");
    const customRole = screen.getByLabelText("customRoleValue");
    expect(customRole).toHaveValue(currentAgent.role);
    fireEvent.change(customRole, { target: { value: "qa" } });
    expect(customRole).toBeInTheDocument();
    fireEvent.change(customRole, { target: { value: "qa-lead" } });
    await user.click(screen.getByRole("button", { name: "saveAgent" }));
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(JSON.parse(String(fetchMock.mock.calls[2][1]?.body))).toMatchObject({
      expected_updated_at: currentAgent.updated_at,
      role: "qa-lead",
      company_id: currentAgent.company_id,
      agent_id: currentAgent.agent_id,
      display_name: currentAgent.display_name,
      title: currentAgent.title,
      domain: currentAgent.domain,
      capabilities: currentAgent.capabilities,
      responsibilities: currentAgent.responsibilities,
      permissions: currentAgent.permissions,
      budget_policy_id: currentAgent.budget_policy_id,
      adapter_config: currentAgent.adapter_config,
    });
  }, 15_000);
});
