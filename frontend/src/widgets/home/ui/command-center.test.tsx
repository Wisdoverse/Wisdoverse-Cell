import { render, screen, waitFor } from "@testing-library/react";
import * as intl from "next-intl";
import { renderToString } from "react-dom/server";
import { SWRConfig } from "swr";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { ControlPlaneAgentDefinition } from "@/entities/agent";
import type {
  ControlPlaneAgentRun,
  ControlPlaneApproval,
  ControlPlaneWorkItem,
} from "@/entities/control-plane";
import messages from "@/messages/en.json";
import { CommandCenter } from "./command-center";
import { PendingApprovals } from "./pending-approvals";

vi.mock("@/entities/agent/api/control-plane-agents", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/entities/agent/api/control-plane-agents")>();
  return {
    ...actual,
    listControlPlaneAgents: vi.fn(),
  };
});

vi.mock("@/entities/control-plane/api/control-plane", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/entities/control-plane/api/control-plane")>();
  return {
    ...actual,
    listControlPlaneApprovals: vi.fn(),
    listControlPlaneRuns: vi.fn(),
    listControlPlaneWorkItems: vi.fn(),
  };
});

import { listControlPlaneAgents } from "@/entities/agent/api/control-plane-agents";
import {
  listControlPlaneApprovals,
  listControlPlaneRuns,
  listControlPlaneWorkItems,
} from "@/entities/control-plane/api/control-plane";

const NOW = "2026-05-09T07:00:00.000Z";

function makeAgent(): ControlPlaneAgentDefinition {
  return {
    role_id: "role_requirement-manager",
    company_id: "cmp_wisdoverse_cell",
    agent_id: "requirement-manager",
    display_name: "Requirement Manager",
    agent_kind: "business_runtime_agent",
    interaction_mode: "internal",
    role: "requirement-agent",
    title: "Requirement Manager Agent",
    domain: "product",
    reports_to_agent_id: null,
    adapter_type: "builtin",
    adapter_config: {},
    context_sources: [],
    capabilities: [],
    responsibilities: [],
    subscribed_events: [],
    published_events: [],
    permissions: [],
    budget_policy_id: null,
    escalation_policy: {},
    status: "active",
    created_by: "test",
    metadata: {},
    created_at: NOW,
    updated_at: NOW,
  };
}

function makeRun(status: ControlPlaneAgentRun["status"]): ControlPlaneAgentRun {
  return {
    run_id: `run_${status}`,
    company_id: "cmp_wisdoverse_cell",
    agent_id: "requirement-manager",
    status,
    trace_id: null,
    goal_id: null,
    work_item_id: null,
    trigger_event_id: null,
    input_event: null,
    output_events: [],
    started_at: NOW,
    completed_at: status === "running" || status === "pending" ? null : NOW,
    error_category: null,
    error_message: null,
    last_successful_step: null,
    cost_usd: 1.5,
    input_tokens: 100,
    output_tokens: 50,
    metadata: {},
  };
}

function makeWorkItem(status: ControlPlaneWorkItem["status"]): ControlPlaneWorkItem {
  return {
    work_item_id: `work_${status}`,
    company_id: "cmp_wisdoverse_cell",
    title: "Review customer-risk deployment",
    description: "",
    status,
    priority: "high",
    goal_id: "goal_test",
    owner_agent_id: "requirement-manager",
    owner_user_id: null,
    source: "test",
    external_ref: null,
    dependencies: [],
    approval_required: status === "awaiting_approval",
    metadata: {},
    created_at: NOW,
    updated_at: NOW,
  };
}

function makeApproval(): ControlPlaneApproval {
  return {
    approval_id: "approval_test",
    company_id: "cmp_wisdoverse_cell",
    category: "technical",
    status: "pending",
    requested_by: "test",
    source_agent_id: "requirement-manager",
    proposed_action: "Approve deployment",
    reason: "Needs review",
    risk: "Low",
    rollback_note: "Rollback",
    affected_resources: [],
    artifact_links: [],
    run_id: null,
    work_item_id: null,
    goal_id: null,
    trace_id: null,
    resolved_by: null,
    resolved_at: null,
    expires_at: null,
    metadata: {},
    created_at: NOW,
    updated_at: NOW,
  };
}

function readMetric(label: string): string | null {
  const labelEl = screen.getByText(label, { selector: "p" });
  return labelEl.closest("div")?.querySelector(".text-3xl")?.textContent ?? null;
}

describe("CommandCenter", () => {
  beforeEach(() => {
    vi.mocked(listControlPlaneAgents).mockReset();
    vi.mocked(listControlPlaneApprovals).mockReset();
    vi.mocked(listControlPlaneRuns).mockReset();
    vi.mocked(listControlPlaneWorkItems).mockReset();
  });

  it("does not count a catalog-active agent with only a completed run as running", async () => {
    vi.mocked(listControlPlaneAgents).mockResolvedValue({
      agents: [makeAgent()],
      total: 1,
    });
    vi.mocked(listControlPlaneRuns).mockResolvedValue({
      runs: [makeRun("succeeded")],
    });
    vi.mocked(listControlPlaneWorkItems).mockResolvedValue({
      work_items: [],
      total: 0,
    });
    vi.mocked(listControlPlaneApprovals).mockResolvedValue({
      approvals: [],
    });

    render(
      <SWRConfig value={{ provider: () => new Map() }}>
        <CommandCenter />
      </SWRConfig>,
    );

    await waitFor(() => {
      expect(readMetric("stats.running")).toBe("0");
    });
    expect(readMetric("stats.attention")).toBe("0");
    expect(readMetric("stats.errors")).toBe("0");
    expect(readMetric("stats.pendingApprovals")).toBe("0");
  });

  it("renders the operator command center with live queue and approval signals", async () => {
    vi.mocked(listControlPlaneAgents).mockResolvedValue({
      agents: [makeAgent()],
      total: 1,
    });
    vi.mocked(listControlPlaneRuns).mockResolvedValue({
      runs: [makeRun("running")],
    });
    vi.mocked(listControlPlaneWorkItems).mockResolvedValue({
      work_items: [makeWorkItem("blocked"), makeWorkItem("awaiting_approval")],
      total: 2,
    });
    vi.mocked(listControlPlaneApprovals).mockResolvedValue({
      approvals: [makeApproval()],
    });

    render(
      <SWRConfig value={{ provider: () => new Map() }}>
        <CommandCenter />
      </SWRConfig>,
    );

    await waitFor(() => {
      expect(readMetric("stats.running")).toBe("1");
    });
    expect(readMetric("stats.attention")).toBe("3");
    expect(readMetric("stats.pendingApprovals")).toBe("1");
    expect(screen.getByText("focus.resolveBlockers.title")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /focus\.resolveBlockers\.cta/ })).toHaveAttribute(
      "href",
      "/en/workflows",
    );
    expect(screen.getByText("commandCenter.priorityTitle")).toBeInTheDocument();
    expect(screen.getByText("Review customer-risk deployment")).toBeInTheDocument();
  });

  it.each([
    { page: { next_cursor: "older-page" }, pending: "200+", attention: "201+" },
    { page: {}, pending: "≥200", attention: "≥201" },
    { page: { next_cursor: null }, pending: "200", attention: "201" },
  ])("shows $pending pending requests and $attention attention signals", async ({
    page, pending, attention,
  }) => {
    const work = makeWorkItem("awaiting_approval");
    const approval = { ...makeApproval(), work_item_id: work.work_item_id };
    vi.mocked(listControlPlaneAgents).mockResolvedValue({ agents: [], total: 0 });
    vi.mocked(listControlPlaneRuns).mockResolvedValue({ runs: [] });
    vi.mocked(listControlPlaneWorkItems).mockResolvedValue({ work_items: [work], total: 1 });
    vi.mocked(listControlPlaneApprovals).mockResolvedValue({
      approvals: Array.from({ length: 200 }, (_, index) => ({
        ...approval,
        approval_id: `approval_${index}`,
      })),
      ...page,
    });

    const { NextIntlClientProvider, useTranslations } = await vi.importActual<typeof intl>("next-intl");
    const translation = vi.spyOn(intl, "useTranslations").mockImplementation(useTranslations);
    try {
      render(
        <SWRConfig value={{ provider: () => new Map() }}>
          <NextIntlClientProvider locale="en" messages={messages} timeZone="UTC">
            <CommandCenter />
            <PendingApprovals />
          </NextIntlClientProvider>
        </SWRConfig>,
      );

      await screen.findByText(messages.home.stats.attention);
      expect(readMetric(messages.home.stats.pendingApprovals)).toBe(pending);
      expect(readMetric(messages.home.stats.attention)).toBe(attention);
      expect(listControlPlaneApprovals).toHaveBeenCalledTimes(1);
      expect(listControlPlaneApprovals).toHaveBeenCalledWith({ status: "pending", limit: 200 });
      const badge = messages.home.commandCenter.focus.reviewApprovals.badge.replace("{count}", pending);
      expect(screen.getByText(badge)).toBeVisible();
      expect(screen.getByRole("heading", {
        name: (name) => name.startsWith(messages.home.pendingApprovals) && name.endsWith(`(${pending})`),
      })).toBeVisible();
    } finally {
      translation.mockRestore();
    }
  });

  it("keeps the home heading and navigation while a read is pending or fails", async () => {
    const runs = Promise.withResolvers<Awaited<ReturnType<typeof listControlPlaneRuns>>>();
    vi.mocked(listControlPlaneAgents).mockResolvedValue({ agents: [], total: 0 });
    vi.mocked(listControlPlaneApprovals).mockResolvedValue({ approvals: [] });
    vi.mocked(listControlPlaneRuns).mockReturnValue(runs.promise);
    vi.mocked(listControlPlaneWorkItems).mockResolvedValue({ work_items: [], total: 0 });
    const page = (
      <SWRConfig value={{ provider: () => new Map(), shouldRetryOnError: false }}>
        <CommandCenter />
      </SWRConfig>
    );
    const container = document.body.appendChild(document.createElement("div"));
    container.innerHTML = renderToString(page);
    const heading = screen.getByRole("heading", { level: 1, name: "title" });
    const link = screen.getByRole("link", { name: "commandCenter.actions.workflows" });
    expect(link).toHaveAttribute("href", "/en/workflows");

    render(page, { container, hydrate: true });
    expect(heading).toHaveTextContent(/^greeting\.(morning|afternoon|evening)$/);
    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(screen.queryByText("stats.running")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /focus\./ })).not.toBeInTheDocument();

    await waitFor(() => expect(listControlPlaneRuns).toHaveBeenCalled());
    runs.reject(new Error("Run data unavailable"));
    expect(await screen.findByRole("alert")).toHaveTextContent("error");
    expect(heading).toBeVisible();
    expect(link).toBeVisible();
    expect(screen.queryByText("stats.running")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /focus\./ })).not.toBeInTheDocument();
  });
});
