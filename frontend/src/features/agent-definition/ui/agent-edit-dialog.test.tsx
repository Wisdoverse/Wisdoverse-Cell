import { fireEvent, render, screen } from "@testing-library/react";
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

  it("preserves the adapter configuration and approval intent on an unrelated edit", async () => {
    const user = userEvent.setup(userOptions);
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json(governedAgent));
    vi.stubGlobal("fetch", fetchMock);
    render(<AgentEditDialog agent={governedAgent} availableAgents={[]} />);

    await user.click(screen.getByRole("button", { name: "editAgent" }));
    fireEvent.change(screen.getByLabelText("capabilities"), { target: { value: "review architecture" } });
    await user.click(screen.getByRole("button", { name: "saveAgent" }));

    expect(fetchMock).toHaveBeenCalledOnce();
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(body).toMatchObject({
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

  it("starts with empty adapter-specific fields when switching adapter types", async () => {
    const user = userEvent.setup(userOptions);
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(Response.json(governedAgent));
    vi.stubGlobal("fetch", fetchMock);
    render(<AgentEditDialog agent={governedAgent} availableAgents={[]} />);

    await user.click(screen.getByRole("button", { name: "editAgent" }));
    await user.click(screen.getByRole("button", { name: "showAdvanced" }));
    await user.click(screen.getByRole("combobox", { name: "adapterType" }));
    await user.click(await screen.findByRole("option", { name: "adapterTypeOptions.http" }));
    expect(screen.getByLabelText("command")).toHaveValue("");
    expect(screen.getByLabelText("workingDirectory")).toHaveValue("");
    fireEvent.change(screen.getByLabelText("baseUrl"), { target: { value: "https://agents.internal" } });
    await user.click(screen.getByRole("button", { name: "saveAgent" }));

    expect(fetchMock).toHaveBeenCalledOnce();
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(body.adapter_type).toBe("http");
    expect(body.adapter_config).toEqual({
      base_url: "https://agents.internal",
      max_cost_usd: 0.01,
      heartbeat_enabled: true,
      heartbeat_interval_seconds: 600,
    });
    expect(body.permissions).toEqual(governedAgent.permissions);
    expect(body.budget_policy_id).toBe(governedAgent.budget_policy_id);
  }, 15_000);

  it("rejects a stale draft and reloads the current role before allowing another save", async () => {
    const user = userEvent.setup(userOptions);
    const currentAgent = {
      ...governedAgent,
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
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body)).expected_updated_at).toBe(governedAgent.updated_at);

    await user.click(screen.getByRole("button", { name: "reloadAgent" }));
    expect(fetchMock.mock.calls[1][0]).toBe("/api/operator/control-plane/agents/cto?company_id=cmp_review");
    expect(screen.getByLabelText("capabilities")).toHaveValue("current capability");
    await user.click(screen.getByRole("button", { name: "saveAgent" }));
    expect(JSON.parse(String(fetchMock.mock.calls[2][1]?.body))).toMatchObject({
      expected_updated_at: currentAgent.updated_at,
      permissions: currentAgent.permissions,
      budget_policy_id: currentAgent.budget_policy_id,
      adapter_config: currentAgent.adapter_config,
    });
  }, 15_000);
});
