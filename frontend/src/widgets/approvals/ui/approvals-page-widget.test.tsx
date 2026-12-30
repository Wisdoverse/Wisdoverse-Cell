import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { toast } from "sonner";
import { SWRConfig } from "swr";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ControlPlaneApproval } from "@/entities/control-plane";
import messages from "@/messages/en.json";
import japaneseMessages from "@/messages/ja.json";
import chineseMessages from "@/messages/zh.json";

import { ApprovalsPageWidget } from "./approvals-page-widget";

vi.unmock("next-intl");

const approvalsPath = "/api/operator/control-plane/approvals";
const olderCursor = "server/page+anchor=1";
const firstHash = "a".repeat(64);
const nextHash = "b".repeat(64);
const scheduledApproval: ControlPlaneApproval = {
  approval_id: "apr_01nkenpq800000000000000001",
  company_id: "cmp_recurring_review",
  category: "technical",
  status: "pending",
  requested_by: "control-plane:scheduler",
  source_agent_id: "dev-agent",
  proposed_action: "Execute agent:dev-agent using http",
  reason: "Review the bound dispatch intent before any executor call.",
  risk: "The executor can produce external effects and incur the declared cost ceiling.",
  rollback_note: "Pause the role; uncertain external effects require reconciliation.",
  affected_resources: ["agent:dev-agent"],
  artifact_links: [],
  run_id: null,
  work_item_id: null,
  goal_id: null,
  trace_id: null,
  resolved_by: null,
  resolved_at: null,
  expires_at: "2030-07-15T14:00:41+00:00",
  metadata: {
    execution_namespace: "scheduled_heartbeat",
    heartbeat_review_version: 1,
    reviewed_action: "wakeup",
    execution_intent_hash: firstHash,
    execution_key: "heartbeat:dev-agent:360:1910268000",
    reviewed_adapter_type: "http",
    cost_ceiling_usd: "0.123456",
    reviewed_parameters: {
      trigger: "heartbeat",
      scheduled_at: "2030-07-14T14:00:00+00:00",
      heartbeat_interval_seconds: 360,
    },
  },
  created_at: "2030-07-14T14:00:41+00:00",
  updated_at: "2030-07-14T14:00:41+00:00",
};

const nativePlan = {
  version: 1,
  project_id: 71,
  parent_wp_id: 902,
  intent_hash: firstHash,
  stories: [
    {
      subject: "<em>Publish evidence</em>",
      estimated_hours: 16,
      tasks: [
        { subject: '<a href="https://example.test/report">Upload report</a>', estimated_hours: 3 },
        { subject: "Check report", estimated_hours: 2 },
      ],
    },
    {
      subject: "Archive evidence",
      estimated_hours: 8,
      tasks: [{ subject: "Store evidence", estimated_hours: 1 }],
    },
  ],
};
const nativeApproval: ControlPlaneApproval = {
  ...scheduledApproval,
  approval_id: "apr_01nkenpq800000000000000003",
  company_id: "cmp_delivery",
  requested_by: "agent:pjm-agent",
  source_agent_id: "pjm-agent",
  category: "customer",
  proposed_action: "Write approved decomposition for OP WP#902",
  reason: "Confirm the OpenProject plan before delivery.",
  affected_resources: ["openproject:project:71", "openproject:wp:902", `pjm:wbs:sha256:${firstHash}`],
  artifact_links: ["https://example.test/unverified"],
  run_id: "run_01nkenpq800000000000000001",
  trace_id: "trace_reqmgr_intake_completed_01",
  work_item_id: "wrk_01nkenpq800000000000000001",
  goal_id: "gol_01nkenpq800000000000000001",
  metadata: { native_wbs_review: nativePlan },
};

const workApproval: ControlPlaneApproval = {
  ...scheduledApproval,
  approval_id: "apr_work_review",
  company_id: "cmp_work_review",
  work_item_id: "wrk_review",
  source_agent_id: "executor-agent",
  artifact_links: ["https://example.test/unverified-work-context"],
  metadata: {
    execution_namespace: "work_item_run",
    execution_work_owner: { owner_agent_id: "reviewed-agent", owner_user_id: "reviewed-user" },
    reviewed_adapter_type: "process",
    cost_ceiling_usd: "0.123456",
    reviewed_parameters: { secret: "private runtime input" },
  },
};

const workItemRunApproval: ControlPlaneApproval = {
  ...workApproval,
  goal_id: "gol_work_review",
};

const fetchMock = vi.fn<typeof fetch>();
let pending: ControlPlaneApproval[];

function renderInbox(locale = "en", catalog = messages) {
  return render(
    <SWRConfig value={{ provider: () => new Map(), focusThrottleInterval: 0 }}>
      <NextIntlClientProvider locale={locale} messages={catalog} timeZone="UTC">
        <ApprovalsPageWidget />
      </NextIntlClientProvider>
    </SWRConfig>,
  );
}

function decisionRequests() {
  return fetchMock.mock.calls.filter(([, options]) => options?.method === "POST");
}

function approvalQueries() {
  return fetchMock.mock.calls
    .map(([input]) => new URL(String(input), "http://localhost"))
    .filter((url) => url.pathname === approvalsPath)
    .map((url) => Object.fromEntries(url.searchParams));
}

function mockOlderPage(readOlder: () => Response) {
  const defaultFetch = fetchMock.getMockImplementation()!;
  fetchMock.mockImplementation(async (input, options) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname !== approvalsPath) return defaultFetch(input, options);
    const cursor = url.searchParams.get("cursor");
    if (cursor === olderCursor) return readOlder();
    if (cursor === null) return Response.json({ approvals: pending, next_cursor: olderCursor });
    return Response.json({ detail: "Unknown cursor" }, { status: 400 });
  });
}

function decisionBody(approval: ControlPlaneApproval, action: "approve" | "reject") {
  const calls = decisionRequests();
  expect(calls).toHaveLength(1);
  expect(calls[0][0]).toBe(`${approvalsPath}/${approval.approval_id}/${action}`);
  return JSON.parse(String(calls[0][1]?.body));
}

function mockDecisionReceipt(receipt: unknown) {
  const defaultFetch = fetchMock.getMockImplementation()!;
  fetchMock.mockImplementation(async (input, options) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname.startsWith(`${approvalsPath}/`) && options?.method === "POST") {
      pending = [];
      return Response.json(receipt);
    }
    return defaultFetch(input, options);
  });
}

function approveButton() {
  return screen.getByRole("button", { name: /\bapprove\b/i });
}

describe("ApprovalsPageWidget", () => {
  beforeEach(() => {
    pending = [scheduledApproval];
    fetchMock.mockReset().mockImplementation(async (input, options) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === approvalsPath && url.searchParams.get("status") === "pending") {
        return Response.json({ approvals: pending });
      }
      if (url.pathname.startsWith(`${approvalsPath}/`) && options?.method === "POST") {
        pending = [];
        return Response.json({});
      }
      return Response.json({ detail: "Not found" }, { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it.each([
    { label: "missing", pagination: {} },
    { label: "null", pagination: { next_cursor: null } },
  ])(
    "loads bounded pending approvals with a $label cursor",
    async ({ pagination }) => {
      fetchMock.mockResolvedValueOnce(Response.json({ approvals: pending, ...pagination }));
      renderInbox();

      expect(await screen.findByText(scheduledApproval.approval_id)).toBeVisible();
      expect(approvalQueries()).toEqual([{ status: "pending", limit: "200" }]);
      expect(screen.queryByRole("button", { name: "Older requests" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Latest requests" })).not.toBeInTheDocument();
    },
  );

  it("uses the server cursor and refreshes the same page after a reviewed decision", async () => {
    const urgentNative = { ...nativeApproval, metadata: { ...nativeApproval.metadata, urgency: "urgent" } };
    const olderApproval = {
      ...scheduledApproval,
      approval_id: "apr_older_scheduled_review",
      metadata: { ...scheduledApproval.metadata, execution_intent_hash: nextHash },
    };
    pending = [scheduledApproval, urgentNative];
    let olderPending = [olderApproval];
    mockOlderPage(() => Response.json({ approvals: olderPending, next_cursor: null }));
    renderInbox();

    await screen.findByText(scheduledApproval.approval_id);
    expect(screen.getByRole("tab", { name: /^All\s*2$/ })).toBeVisible();
    expect(screen.getAllByRole("article")[0]).toHaveTextContent(urgentNative.approval_id);
    fireEvent.keyDown(screen.getByRole("tab", { name: /^Technical\s*1$/ }), { key: "Enter" });
    expect(screen.getByRole("tab", { name: /^Technical\s*1$/, selected: true })).toBeVisible();
    expect(screen.queryByText(urgentNative.approval_id)).not.toBeInTheDocument();
    expect(screen.getByText(messages.approvals.waitingSummary).previousElementSibling).toHaveTextContent(/^2$/);
    expect(screen.getByText(messages.approvals.readySummary).previousElementSibling).toHaveTextContent(/^1$/);
    fireEvent.click(screen.getByRole("button", { name: "Older requests" }));

    expect(await screen.findByText(olderApproval.approval_id)).toBeVisible();
    expect(screen.queryByText(scheduledApproval.approval_id)).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^All\s*1$/ })).toBeVisible();
    expect(screen.getByRole("tab", { name: /^Technical\s*1$/, selected: true })).toBeVisible();
    expect(screen.getByRole("tab", { name: /^Customer\s*0$/ })).toBeVisible();
    expect(screen.getByText("Counts and filters apply to this page.")).toBeVisible();
    expect(screen.getByText(messages.approvals.waitingSummary).previousElementSibling).toHaveTextContent(/^1$/);
    expect(screen.getByText(messages.approvals.readySummary).previousElementSibling).toHaveTextContent(/^1$/);
    expect(screen.queryByRole("button", { name: "Older requests" })).not.toBeInTheDocument();
    const newestQuery = { status: "pending", limit: "200" };
    const olderQuery = { ...newestQuery, cursor: olderCursor };
    expect(approvalQueries()).toEqual([newestQuery, olderQuery]);

    const decision = Promise.withResolvers<Response>();
    fetchMock.mockReturnValueOnce(decision.promise);
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(approveButton());
    expect(decisionBody(olderApproval, "approve")).toEqual({ reviewed_intent_hash: nextHash });
    const latest = screen.getByRole("button", { name: "Latest requests" });
    expect(latest).toBeDisabled();
    fireEvent.click(latest);
    expect(approvalQueries()).toEqual([newestQuery, olderQuery]);

    olderPending = [];
    await act(async () => decision.resolve(Response.json({})));
    expect(await screen.findByText("No matching approvals on this page")).toBeVisible();
    expect(approvalQueries()).toEqual([newestQuery, olderQuery, olderQuery]);
    fireEvent.click(screen.getByRole("button", { name: "Latest requests" }));
    expect(await screen.findByText(scheduledApproval.approval_id)).toBeVisible();
  });

  it.each([false, true])(
    "reloads the latest page without stale actions (refresh in progress: %s)",
    async (refreshing) => {
      mockOlderPage(() => Response.json({ approvals: [], next_cursor: null }));
      renderInbox();
      const older = await screen.findByRole("button", { name: "Older requests" });
      const slow = Promise.withResolvers<Response>();
      if (refreshing) {
        fetchMock.mockReturnValueOnce(slow.promise);
        fireEvent.focus(window);
        await waitFor(() => expect(approvalQueries()).toHaveLength(2));
      }
      fireEvent.click(older);
      expect(await screen.findByText("No matching approvals on this page")).toBeVisible();

      const latest = Promise.withResolvers<Response>();
      fetchMock.mockReturnValueOnce(latest.promise);
      fireEvent.click(screen.getByRole("button", { name: "Latest requests" }));
      expect(screen.queryByText(scheduledApproval.approval_id)).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Older requests" })).not.toBeInTheDocument();
      const fresh = { ...scheduledApproval, approval_id: "apr_fresh" };
      await act(async () => latest.resolve(Response.json({ approvals: [fresh], next_cursor: null })));
      expect(await screen.findByText(fresh.approval_id)).toBeVisible();
      if (refreshing) {
        await act(async () => slow.resolve(Response.json({ approvals: pending, next_cursor: olderCursor })));
        expect(screen.getByText(fresh.approval_id)).toBeVisible();
        expect(screen.queryByText(scheduledApproval.approval_id)).not.toBeInTheDocument();
      }
      const newest = { status: "pending", limit: "200" };
      expect(approvalQueries().slice(-2)).toEqual([{ ...newest, cursor: olderCursor }, newest]);
    },
  );

  it("reports a completed approval when the operator leaves during submission", async () => {
    const { unmount } = renderInbox();
    fireEvent.click(await screen.findByRole("checkbox"));
    const reply = Promise.withResolvers<Response>();
    fetchMock.mockReturnValueOnce(reply.promise);
    fireEvent.click(approveButton());
    expect(decisionRequests()).toHaveLength(1);
    unmount();
    await act(async () => reply.resolve(Response.json({})));
    expect(toast.error).not.toHaveBeenCalled();
    expect(toast.success).toHaveBeenCalledWith(messages.approvals.approved);
    expect(approvalQueries()).toHaveLength(1);
  });
  it("offers a return to the latest requests after an older page fails", async () => {
    mockOlderPage(() => Response.json({ detail: "Page unavailable" }, { status: 404 }));
    renderInbox();

    fireEvent.click(await screen.findByRole("button", { name: "Older requests" }));
    expect(await screen.findByText(messages.common.error)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Latest requests" }));
    expect(await screen.findByText(scheduledApproval.approval_id)).toBeVisible();
  });

  it("shows the reviewed scheduled wakeup evidence", async () => {
    const { container } = renderInbox();
    await screen.findByRole("button", { name: /\bapprove\b/i });

    for (const value of [
      scheduledApproval.company_id,
      scheduledApproval.source_agent_id,
      /\bHTTP wakeup\b/i,
      /^heartbeat$/i,
      /(?:2030-07-14|Jul(?:y)? 14,? 2030|7\/14\/2030).*(?:14:00:00|2:00:00)(?:\.0+)?\s*(?:PM\s*)?(?:Z|\+00:00|UTC|GMT)/i,
      /\b360\b/,
      /\b0\.123456\b/,
      /(?:2030-07-15|Jul(?:y)? 15,? 2030|7\/15\/2030).*(?:14:00:41|2:00:41)(?:\.0+)?\s*(?:PM\s*)?(?:Z|\+00:00|UTC|GMT)/i,
    ]) {
      expect.soft(screen.queryByText(value), String(value)).toBeVisible();
    }
    expect(container).toHaveTextContent(/\bUSD\b|\$/);
  });

  it.each(["0.123456", "1000000.000000"])("requires acknowledgement for a USD ceiling of %s", async (ceiling) => {
    pending = [{
      ...scheduledApproval,
      metadata: { ...scheduledApproval.metadata, cost_ceiling_usd: ceiling },
    }];
    renderInbox();
    const approve = await screen.findByRole("button", { name: /\bapprove\b/i });
    expect.soft(approve).toBeDisabled();
    await act(async () => fireEvent.click(approve));
    expect.soft(decisionRequests()).toHaveLength(0);

    const acknowledgement = screen.getByRole("checkbox");
    expect(acknowledgement).toHaveAccessibleName();
    expect(acknowledgement).not.toBeChecked();
    fireEvent.click(acknowledgement);
    expect(approveButton()).toBeEnabled();

    await act(async () => fireEvent.click(approveButton()));
    expect(decisionBody(scheduledApproval, "approve")).toHaveProperty("reviewed_intent_hash", firstHash);
  });

  describe.each([
    { name: "scheduled HTTP", approval: scheduledApproval },
    { name: "native WBS", approval: { ...nativeApproval, expires_at: "2030-07-15T14:00:41" } },
  ])("$name approval deadline", ({ approval }) => {
    beforeEach(async () => {
      vi.useFakeTimers({ toFake: ["Date", "setTimeout", "clearTimeout", "setInterval", "clearInterval"] });
      vi.setSystemTime(new Date("2030-07-15T14:00:40Z"));
      pending = [approval];
      await act(async () => {
        renderInbox();
      });
    });

    it("accepts the displayed plan one millisecond before expiry", async () => {
      await act(async () => vi.advanceTimersByTimeAsync(999));
      fireEvent.click(screen.getByRole("checkbox"));
      await act(async () => fireEvent.click(approveButton()));
      expect(decisionBody(approval, "approve")).toHaveProperty("reviewed_intent_hash", firstHash);
    });

    it("expires consent on an open card without refreshing", async () => {
      const checkbox = screen.getByRole("checkbox");
      fireEvent.click(checkbox);
      expect(approveButton()).toBeEnabled();

      await act(async () => vi.advanceTimersByTimeAsync(1_000));
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(approveButton()).toBeDisabled();
      expect(checkbox).not.toBeChecked();
      expect(checkbox).toBeDisabled();
      expect(screen.getByText("This review has expired.")).toBeVisible();

      const reject = screen.getByRole("button", { name: /\breject\b/i });
      expect(reject).toBeEnabled();
      await act(async () => fireEvent.click(reject));
      const body = decisionBody(approval, "reject");
      expect(body).toHaveProperty("resolved_by", "human:operator");
      expect(body).not.toHaveProperty("reviewed_intent_hash");
    });

    it.each(["acknowledging", "approving"])("checks for clock jumps before %s", async (step) => {
      const checkbox = screen.getByRole("checkbox");
      if (step === "approving") fireEvent.click(checkbox);
      vi.setSystemTime(new Date("2030-07-15T14:00:41Z"));
      fireEvent.click(step === "acknowledging" ? checkbox : approveButton());
      expect(decisionRequests()).toHaveLength(0);
      expect(checkbox).not.toBeChecked();
      expect(approveButton()).toBeDisabled();
      expect(screen.getByText("This review has expired.")).toBeVisible();
    });
  });

  it.each(["2030-02-30T12:00:00Z", "2030-07-15T14:00:41+02:00", "2030-07-15"])(
    "blocks native confirmation for invalid UTC expiry %s",
    async (expires_at) => {
      pending = [{ ...nativeApproval, expires_at }];
      renderInbox();
      expect(await screen.findByRole("button", { name: /\bapprove\b/i })).toBeDisabled();
      expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: /\breject\b/i })).toBeEnabled();
    },
  );

  it("requires renewed acknowledgement when SWR returns a different intent", async () => {
    renderInbox();
    fireEvent.click(await screen.findByRole("checkbox"));
    expect(approveButton()).toBeEnabled();

    pending = [{
      ...scheduledApproval,
      metadata: {
        ...scheduledApproval.metadata,
        execution_intent_hash: nextHash,
        cost_ceiling_usd: "0.654321",
      },
    }];
    fireEvent.focus(window);
    expect(await screen.findByText(/\b0\.654321\b/)).toBeVisible();
    expect(screen.getByRole("checkbox")).not.toBeChecked();
    expect(approveButton()).toBeDisabled();

    fireEvent.click(screen.getByRole("checkbox"));
    await act(async () => fireEvent.click(approveButton()));
    expect(decisionBody(scheduledApproval, "approve")).toHaveProperty("reviewed_intent_hash", nextHash);
  });

  it.each([
    { locale: "en", catalog: messages, label: "View work item" },
    { locale: "ja", catalog: japaneseMessages, label: "作業項目を表示" },
    { locale: "zh", catalog: chineseMessages, label: "查看工作项" },
  ])("links an approved work item from the inbox in $locale after its card disappears", async ({
    locale, catalog, label,
  }) => {
    const approval = workItemRunApproval;
    pending = [approval];
    mockDecisionReceipt({ approval_id: approval.approval_id, status: "approved", approved: true });
    renderInbox(locale, catalog);

    await screen.findByText(approval.approval_id);
    await act(async () => fireEvent.click(await screen.findByRole("button", { name: catalog.approvals.approve })));

    await waitFor(() => expect(screen.queryByText(approval.approval_id)).not.toBeInTheDocument());
    const link = await screen.findByRole("link", { name: label });
    expect(link).toBeVisible();
    const destination = new URL(link.getAttribute("href")!, "http://localhost");
    expect(destination.pathname).toBe(`/${locale}/workflows`);
    expect(Array.from(destination.searchParams.entries())).toEqual([
      ["goal_id", approval.goal_id],
      ["work_item_id", approval.work_item_id],
      ["approval_id", approval.approval_id],
    ]);
    expect(destination.hash).toBe("");
    expect(decisionRequests()).toHaveLength(1);
    expect(decisionRequests()[0][0]).toBe(`${approvalsPath}/${approval.approval_id}/approve`);
  });

  it("finds previously approved work across read-only history pages after reopening the inbox", async () => {
    const approval: ControlPlaneApproval = {
      ...workItemRunApproval,
      proposed_action: "Run the reviewed work item",
      metadata: { ...workItemRunApproval.metadata, execution_key: "reviewed-work-key" },
    };
    pending = [approval];
    mockDecisionReceipt({ approval_id: approval.approval_id, status: "approved", approved: true });
    const firstInbox = renderInbox();
    fireEvent.click(await screen.findByRole("button", { name: messages.approvals.approve }));
    await screen.findByRole("link", { name: messages.approvals.viewWorkItem });
    await waitFor(() => expect(screen.queryByText(approval.proposed_action)).not.toBeInTheDocument());
    expect(decisionRequests()).toHaveLength(1);
    firstInbox.unmount();

    const past: ControlPlaneApproval = {
      ...approval,
      status: "approved",
      resolved_by: "human:operator",
      resolved_at: approval.updated_at,
    };
    const unrelated = Array.from({ length: 200 }, (_, index): ControlPlaneApproval => ({
      ...past,
      approval_id: `apr_unrelated_${index}`,
      work_item_id: `wrk_unrelated_${index}`,
      goal_id: `gol_unrelated_${index}`,
      metadata: { execution_namespace: "manual_wakeup" },
    }));
    pending = [scheduledApproval];
    fetchMock.mockClear();
    const defaultFetch = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input, options) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === approvalsPath && url.searchParams.get("status") === "approved") {
        const cursor = url.searchParams.get("cursor");
        if (cursor === null) return Response.json({ approvals: unrelated, next_cursor: olderCursor });
        if (cursor === olderCursor) return Response.json({ approvals: [past], next_cursor: null });
      }
      return defaultFetch(input, options);
    });
    renderInbox();

    const pendingQuery = { status: "pending", limit: "200" };
    const approvedQuery = { status: "approved", limit: "200" };
    expect(await screen.findByText(scheduledApproval.approval_id)).toBeVisible();
    expect(screen.queryByText(approval.proposed_action)).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: messages.approvals.viewWorkItem })).not.toBeInTheDocument();
    expect(approvalQueries()).toEqual([pendingQuery]);

    fireEvent.click(screen.getByRole("button", { name: "Approved work history" }));
    const older = await screen.findByRole("button", { name: messages.approvals.olderRequests });
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: messages.approvals.approve })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: messages.approvals.reject })).not.toBeInTheDocument();
    fireEvent.click(older);

    const link = await screen.findByRole("link", { name: messages.approvals.viewWorkItem });
    expect(link).toHaveAttribute(
      "href",
      `/en/workflows?goal_id=${past.goal_id}&work_item_id=${past.work_item_id}&approval_id=${past.approval_id}`,
    );
    expect(screen.queryByRole("button", { name: messages.approvals.approve })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: messages.approvals.reject })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: messages.approvals.olderRequests })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Pending requests" }));
    expect(await screen.findByText(scheduledApproval.approval_id)).toBeVisible();
    expect(screen.queryByRole("link", { name: messages.approvals.viewWorkItem })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: messages.approvals.latestRequests })).not.toBeInTheDocument();
    expect(approvalQueries()).toEqual([pendingQuery, approvedQuery, { ...approvedQuery, cursor: olderCursor }, pendingQuery]);
    expect(decisionRequests()).toHaveLength(0);
  });

  it("ignores an approved history response after returning to pending requests", async () => {
    renderInbox();
    await screen.findByText(scheduledApproval.approval_id);
    const history = Promise.withResolvers<Response>();
    fetchMock.mockReturnValueOnce(history.promise);
    fireEvent.click(screen.getByRole("button", { name: "Approved work history" }));
    await waitFor(() => expect(approvalQueries().at(-1)).toEqual({ status: "approved", limit: "200" }));
    expect(screen.queryByRole("button", { name: messages.approvals.approve })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Pending requests" }));
    expect(await screen.findByText(scheduledApproval.approval_id)).toBeVisible();

    const approvedWork: ControlPlaneApproval = { ...workItemRunApproval, status: "approved" };
    await act(async () => history.resolve(Response.json({ approvals: [approvedWork], next_cursor: olderCursor })));
    expect(screen.getByText(scheduledApproval.approval_id)).toBeVisible();
    expect(screen.queryByRole("link", { name: messages.approvals.viewWorkItem })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: messages.approvals.olderRequests })).not.toBeInTheDocument();
    expect(approvalQueries().at(-1)).toEqual({ status: "pending", limit: "200" });
    expect(decisionRequests()).toHaveLength(0);
  });

  it("limits approved history links to valid work item run approvals (#749)", async () => {
    const statuses = ["pending", "approved", "rejected", "expired", "cancelled"] as const;
    const namespaces = ["work_item_run", "manual_wakeup", undefined] as const;
    const goalScopes = ["goal", "nil"] as const;
    const workScopes = ["work", "nil"] as const;
    const approvalScopes = ["valid", "bad/id"] as const;
    const approvals = statuses.flatMap((status) =>
      namespaces.flatMap((namespace) =>
        goalScopes.flatMap((goal) =>
          workScopes.flatMap((work) =>
            approvalScopes.map((approval): ControlPlaneApproval => ({
              ...workItemRunApproval,
              status,
              goal_id: goal === "goal" ? "gol_history" : null,
              work_item_id: work === "work" ? "wrk_history" : null,
              approval_id: `apr_${status}_${namespace ?? "none"}_${goal}_${work}_${approval}`,
              metadata: { execution_namespace: namespace, execution_key: "history-fixture-key" },
            })),
          ),
        ),
      ),
    );

    renderInbox();
    await screen.findByText(scheduledApproval.approval_id);
    fetchMock.mockResolvedValueOnce(Response.json({ approvals, next_cursor: null }));
    fireEvent.click(screen.getByRole("button", { name: messages.approvals.approvedWorkHistory }));

    const link = await screen.findByRole("link", { name: messages.approvals.viewWorkItem });
    expect(screen.getAllByRole("link")).toEqual([link]);
    expect(link).toHaveAttribute(
      "href",
      "/en/workflows?goal_id=gol_history&work_item_id=wrk_history&approval_id=apr_approved_work_item_run_goal_work_valid",
    );
    expect(screen.queryByRole("button", { name: messages.approvals.approve })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: messages.approvals.reject })).not.toBeInTheDocument();
    expect(decisionRequests()).toHaveLength(0);
  });

  const approved = { approval_id: workItemRunApproval.approval_id, status: "approved", approved: true };
  it("keeps each decision linked to its own work when replies arrive in reverse order", async () => {
    const first = workItemRunApproval;
    const second = { ...first, approval_id: "apr_second", work_item_id: "work_second" };
    pending = [first, second];
    const early = Promise.withResolvers<Response>();
    const defaultFetch = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input, options) => {
      if (options?.method !== "POST") return defaultFetch(input, options);
      if (String(input).endsWith(`/${first.approval_id}/approve`)) return early.promise;
      pending = [first];
      return Response.json({ ...approved, approval_id: second.approval_id });
    });
    renderInbox();
    const buttons = await screen.findAllByRole("button", { name: messages.approvals.approve });
    fireEvent.click(buttons[0]);
    fireEvent.click(buttons[1]);
    const name = messages.approvals.viewWorkItem;
    expect(await screen.findByRole("link", { name })).toHaveAttribute("href", expect.stringContaining(second.approval_id));
    pending = [];
    await act(async () => early.resolve(Response.json(approved)));
    const links = screen.getAllByRole("link", { name });
    expect(links).toHaveLength(2);
    for (const row of [first, second]) {
      const link = links.find((el) => el.getAttribute("href")?.endsWith(`approval_id=${row.approval_id}`));
      expect(link).toHaveAttribute("href", expect.stringContaining(`work_item_id=${row.work_item_id}&`));
      expect(link).toHaveAccessibleDescription(expect.stringContaining(row.approval_id));
    }
  });

  it.each([
    { name: "rejection", action: "reject", receipt: { status: "rejected", approved: false } },
    { name: "negative approval flag", receipt: { approved: false } },
    { name: "non-approved status", receipt: { status: "pending" } },
    { name: "mismatched receipt ID", receipt: { approval_id: "apr_other" } },
    { name: "manual wake", scope: { metadata: { ...workApproval.metadata, execution_namespace: "manual_wakeup" } } },
    { name: "missing goal", scope: { goal_id: null } },
    { name: "missing work item", scope: { work_item_id: null } },
  ])("does not link a work item after $name", async ({ scope, action = "approve", receipt }) => {
    const approval = { ...workItemRunApproval, ...scope };
    pending = [approval];
    mockDecisionReceipt({ ...approved, ...receipt });
    renderInbox();

    const label = action === "approve" ? messages.approvals.approve : messages.approvals.reject;
    await act(async () => fireEvent.click(await screen.findByRole("button", { name: label })));

    await waitFor(() => expect(screen.queryByText(approval.approval_id)).not.toBeInTheDocument());
    expect(screen.queryByRole("link", { name: "View work item" })).not.toBeInTheDocument();
    expect(decisionRequests()).toHaveLength(1);
  });

  it.each([
    { execution_intent_hash: undefined },
    { reviewed_parameters: undefined },
    { heartbeat_review_version: 2 },
    { heartbeat_custom_action: true },
    { cost_ceiling_usd: "1000000.000001" },
    { execution_key: "heartbeat:dev-agent:360:1910268360" },
  ])("keeps rejection available when review evidence is invalid (%o)", async (metadata) => {
    pending = [{ ...scheduledApproval, metadata: { ...scheduledApproval.metadata, ...metadata } }];
    renderInbox();
    expect.soft(await screen.findByRole("button", { name: /\bapprove\b/i })).toBeDisabled();
    expect.soft(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    const reject = screen.getByRole("button", { name: /\breject\b/i });
    expect(reject).toBeEnabled();
    await act(async () => fireEvent.click(reject));
    expect(decisionBody(scheduledApproval, "reject")).not.toHaveProperty("reviewed_intent_hash");
  });

  it("keeps incomplete scheduled reviews identifiable and rejectable", async () => {
    const legacy: ControlPlaneApproval = {
      ...scheduledApproval,
      approval_id: "apr_01nkenpq800000000000000003",
      company_id: "cmp_legacy_scheduled_review",
      source_agent_id: "legacy-agent",
      artifact_links: ["https://example.test/legacy-evidence"],
      metadata: {
        execution_namespace: "scheduled_heartbeat",
        reviewed_adapter_type: "http",
        reviewed_parameters: { arbitrary_metadata: "must not be shown" },
      },
    };
    const unsupported: ControlPlaneApproval = {
      ...scheduledApproval,
      approval_id: "apr_01nkenpq800000000000000004",
      company_id: "cmp_unsupported_scheduled_review",
      source_agent_id: "unsupported-agent",
      artifact_links: ["https://example.test/unsupported-evidence"],
      metadata: { ...scheduledApproval.metadata, heartbeat_review_version: 2 },
    };
    pending = [legacy, unsupported];
    renderInbox();

    for (const approval of [legacy, unsupported]) {
      const id = await screen.findByText(approval.approval_id);
      expect(id).toBeVisible();
      const article = id.closest("article");
      if (!article) throw new Error("Missing scheduled review card");
      const card = within(article);
      expect(card.getByText(approval.company_id)).toBeVisible();
      expect(card.getByText(approval.source_agent_id)).toBeVisible();
      expect(card.getByRole("button", { name: /approve/i })).toBeDisabled();
      expect(card.queryByRole("link")).not.toBeInTheDocument();
      expect(card.queryByText("must not be shown")).not.toBeInTheDocument();
      if (approval === unsupported) {
        await act(async () => fireEvent.click(card.getByRole("button", { name: /reject/i })));
      }
    }
    expect(decisionBody(unsupported, "reject")).not.toHaveProperty("reviewed_intent_hash");
  });

  it("keeps explicitly marked custom HTTP actions on the generic approval path", async () => {
    const custom = {
      ...scheduledApproval,
      metadata: {
        execution_namespace: "scheduled_heartbeat",
        reviewed_adapter_type: "http",
        heartbeat_custom_action: true,
      },
    };
    pending = [custom];
    renderInbox();

    expect(await screen.findByText(custom.proposed_action)).toBeVisible();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    await act(async () => fireEvent.click(approveButton()));
    expect(decisionBody(custom, "approve")).not.toHaveProperty("reviewed_intent_hash");
  });

  it("shows ordered native work and blocks approval before review", async () => {
    pending = [nativeApproval];
    const { container } = renderInbox();
    const approve = await screen.findByRole("button", { name: /\bapprove\b/i });
    expect.soft(screen.queryByRole("heading", { name: nativeApproval.proposed_action })).toBeVisible();
    expect.soft(screen.queryByRole("link")).not.toBeInTheDocument();
    expect.soft(container).not.toHaveTextContent(nativeApproval.artifact_links[0]);
    expect.soft(approve).toBeDisabled();
    await act(async () => fireEvent.click(approve));
    expect.soft(decisionRequests()).toHaveLength(0);

    const steps = nativePlan.stories.flatMap((story) => [story, ...story.tasks]);
    const planText = steps.flatMap(({ subject, estimated_hours }) => [
      screen.getByText(subject, { exact: true }),
      screen.getByText(`${estimated_hours} h`, { exact: true }),
    ]);
    planText.forEach((element, index) => {
      expect(element).toBeVisible();
      if (index > 0) {
        expect(planText[index - 1].compareDocumentPosition(element) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      }
    });
  });

  it("clears native consent when only the intake trace changes", async () => {
    pending = [nativeApproval];
    renderInbox();
    fireEvent.click(await screen.findByRole("checkbox"));
    expect(approveButton()).toBeEnabled();

    pending = [{ ...nativeApproval, trace_id: "trace_other_intake" }];
    fireEvent.focus(window);
    await waitFor(() => expect(screen.getByRole("checkbox")).not.toBeChecked());
    expect(approveButton()).toBeDisabled();
    expect(decisionRequests()).toHaveLength(0);
  });

  it("requires another review when a native plan or its digest changes", async () => {
    pending = [nativeApproval];
    renderInbox();
    const checkbox = () => screen.getByRole("checkbox", { name: /reviewed.*plan/i });
    expect(await screen.findByRole("checkbox", { name: /reviewed.*plan/i })).not.toBeChecked();

    const [firstStory, secondStory] = nativePlan.stories;
    for (const [subject, intentHash] of [
      ["Publish verified evidence", firstHash],
      ["Publish reviewed evidence", nextHash],
    ]) {
      fireEvent.click(checkbox());
      expect(approveButton()).toBeEnabled();
      pending = [{
        ...nativeApproval,
        affected_resources: ["openproject:project:71", "openproject:wp:902", `pjm:wbs:sha256:${intentHash}`],
        metadata: {
          native_wbs_review: {
            ...nativePlan,
            intent_hash: intentHash,
            stories: [{ ...firstStory, subject }, secondStory],
          },
        },
      }];
      fireEvent.focus(window);
      expect(await screen.findByText(subject, { exact: true })).toBeVisible();
      expect(checkbox()).not.toBeChecked();
      expect(approveButton()).toBeDisabled();
    }

    fireEvent.click(checkbox());
    await act(async () => fireEvent.click(approveButton()));
    expect(decisionBody(nativeApproval, "approve")).toEqual({ reviewed_intent_hash: nextHash });
  });

  it("approves only the native plan selected by its visible approval ID", async () => {
    const firstApproval = nativeApproval;
    const secondApproval = { ...nativeApproval, approval_id: "apr_01nkenpq800000000000000005" };
    pending = [firstApproval, secondApproval];
    renderInbox();

    async function cardById(id: string) {
      const label = await screen.findByText(id, { exact: true });
      expect(label).toBeVisible();
      const article = label.closest("article");
      if (!article) throw new Error("Missing approval card");
      return within(article);
    }

    const firstCard = await cardById(firstApproval.approval_id);
    const firstAcknowledgement = firstCard.getByRole("checkbox", { name: /reviewed.*plan/i });
    const card = await cardById(secondApproval.approval_id);
    const acknowledgement = card.getByRole("checkbox", { name: /reviewed.*plan/i });
    expect(acknowledgement).not.toBeChecked();
    fireEvent.click(acknowledgement);
    expect(firstAcknowledgement).not.toBeChecked();
    expect(firstCard.getByRole("button", { name: /\bapprove\b/i })).toBeDisabled();
    await act(async () => fireEvent.click(card.getByRole("button", { name: /\bapprove\b/i })));

    expect(decisionBody(secondApproval, "approve")).toEqual({ reviewed_intent_hash: firstHash });
  });

  it.each([
    { name: "missing snapshot", metadata: { native_wbs_review: null } },
    { name: "missing intake trace", trace_id: null },
    { name: "blank intake trace", trace_id: " \t " },
    {
      name: "execution intent marker",
      metadata: { ...nativeApproval.metadata, execution_intent_hash: null },
    },
    {
      name: "reviewed intent marker",
      metadata: { ...nativeApproval.metadata, reviewed_intent_hash: null },
    },
    {
      name: "invalid estimate",
      metadata: {
        native_wbs_review: {
          ...nativePlan,
          stories: [{ ...nativePlan.stories[0], estimated_hours: "16" }],
        },
      },
    },
    { name: "mismatched digest", metadata: { native_wbs_review: { ...nativePlan, intent_hash: nextHash } } },
    { name: "mixed markers", metadata: { ...nativeApproval.metadata, heartbeat_review_version: 1 } },
  ])("keeps rejection available for a native review with $name", async ({
    metadata = nativeApproval.metadata, trace_id = nativeApproval.trace_id,
  }) => {
    pending = [{ ...nativeApproval, trace_id, metadata }];
    renderInbox();
    expect.soft(await screen.findByRole("button", { name: /\bapprove\b/i })).toBeDisabled();
    expect.soft(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect.soft(screen.queryByRole("link")).not.toBeInTheDocument();
    const reject = screen.getByRole("button", { name: /\breject\b/i });
    expect(reject).toBeEnabled();
    await act(async () => fireEvent.click(reject));
    expect(decisionBody(nativeApproval, "reject")).not.toHaveProperty("reviewed_intent_hash");
  });

  it.each([
    { locale: "en", catalog: messages },
    { locale: "ja", catalog: japaneseMessages },
    { locale: "zh", catalog: chineseMessages },
  ])("shows reviewed work scope in $locale before a decision", async ({ locale, catalog }) => {
    pending = [workApproval];
    const { container } = renderInbox(locale, catalog);
    const approve = await screen.findByRole("button", { name: catalog.approvals.approve });

    for (const [label, value] of [
      [catalog.approvals.approvalId, workApproval.approval_id],
      [catalog.approvals.workItemCompany, workApproval.company_id],
      [catalog.approvals.workItemId, workApproval.work_item_id],
      [catalog.approvals.workItemReviewExecutor, "executor-agent"],
      [catalog.approvals.workItemReviewAgentOwner, "reviewed-agent"],
      [catalog.approvals.workItemReviewUserOwner, "reviewed-user"],
      [catalog.approvals.workItemReviewAdapter, "process"],
      [catalog.approvals.workItemReviewCeiling, "0.123456 (USD)"],
    ] as const) {
      expect(screen.getByText(label).nextElementSibling).toHaveTextContent(value!);
    }
    expect(screen.getByText(catalog.approvals.workItemReviewExpiry).nextElementSibling?.firstChild)
      .toHaveAttribute("datetime", workApproval.expires_at);
    expect(container).not.toHaveTextContent("private runtime input");
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(decisionRequests()).toHaveLength(0);

    await act(async () => fireEvent.click(approve));
    expect(decisionBody(workApproval, "approve")).toEqual({ resolved_by: "human:operator" });
  });

  it.each([
    { owner: { owner_agent_id: null, owner_user_id: null }, label: "Unassigned" },
    { owner: { owner_agent_id: "[REDACTED]" }, label: "Unavailable" },
  ])("safely labels incomplete and unassigned review evidence", async ({ owner, label }) => {
    pending = [{
      ...workApproval,
      expires_at: "2030-02-31T14:00:41Z",
      metadata: {
        ...workApproval.metadata,
        execution_work_owner: owner,
        reviewed_adapter_type: { detail: "private adapter configuration" },
        cost_ceiling_usd: "Infinity",
      },
    }];
    const { container } = renderInbox();
    await screen.findByRole("button", { name: messages.approvals.reject });
    for (const field of ["Reviewed agent owner ID", "Reviewed human owner ID"]) {
      expect(screen.getByText(field).nextElementSibling).toHaveTextContent(label);
    }
    expect(container).not.toHaveTextContent(/REDACTED|private adapter|Infinity|2030-02-31/);
  });

  it.each([true, false])("shows a safe manual wake summary (linked work: %s)", async (linked) => {
    const approval: ControlPlaneApproval = {
      ...workApproval,
      approval_id: "apr_manual_wake_review",
      requested_by: "human:operator",
      work_item_id: linked ? workApproval.work_item_id : null,
      goal_id: linked ? "gol_manual_wake_review" : null,
      metadata: {
        execution_namespace: "manual_wakeup",
        execution_key: "private-manual-wake-key",
        execution_intent_hash: firstHash,
        reviewed_adapter_type: "process",
        cost_ceiling_usd: "0.123456",
        reviewed_parameters: { note: "private runtime input", work_item: { owner_agent_id: "spoofed-owner", goal_id: "spoofed-goal" } },
        ...(linked && { execution_work_owner: workApproval.metadata.execution_work_owner }),
      },
    };
    pending = [approval];
    const { container } = renderInbox();
    const labels = messages.approvals;
    const approve = await screen.findByRole("button", { name: labels.approve });

    expect(screen.getByText("Manual wake. Check the original request before approving. This summary omits the input.")).toBeVisible();
    for (const [label, value] of [
      [labels.approvalId, approval.approval_id],
      [labels.workItemCompany, approval.company_id],
      [labels.workItemReviewExecutor, approval.source_agent_id],
      [labels.workItemReviewAdapter, "process"],
      [labels.workItemReviewCeiling, "0.123456 (USD)"],
    ] as const) {
      expect(screen.getByText(label).nextElementSibling).toHaveTextContent(value);
    }
    expect(screen.getByText(labels.workItemReviewExpiry).nextElementSibling?.firstChild)
      .toHaveAttribute("datetime", approval.expires_at);
    if (linked) {
      for (const value of [approval.work_item_id!, approval.goal_id!, "reviewed-agent", "reviewed-user"]) {
        expect(screen.getByText(value)).toBeVisible();
      }
    } else {
      for (const label of [labels.workItemId, labels.workItemReviewAgentOwner, labels.workItemReviewUserOwner]) {
        expect(screen.queryByText(label)).not.toBeInTheDocument();
      }
    }
    for (const value of ["private-manual-wake-key", firstHash, "private runtime input", "spoofed-owner", "spoofed-goal", ...approval.artifact_links]) {
      expect(container).not.toHaveTextContent(value);
    }
    expect(screen.queryAllByRole("link").map((link) => link.getAttribute("href")))
      .not.toContain(approval.artifact_links[0]);
    expect(decisionRequests()).toHaveLength(0);

    await act(async () => fireEvent.click(approve));
    expect(decisionBody(approval, "approve")).toEqual({ resolved_by: "human:operator" });
  });

  it.each(["work_item_run", "manual_wakeup"])("refreshes a stale %s approval and keeps rejection available", async (namespace) => {
    pending = [{ ...workApproval, metadata: { ...workApproval.metadata, execution_namespace: namespace } }];
    const defaultFetch = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input, options) => {
      if (options?.method === "POST" && String(input).endsWith("/approve")) {
        return Response.json({ detail: "work_item_owner_changed" }, { status: 409 });
      }
      return defaultFetch(input, options);
    });
    renderInbox();
    await act(async () => fireEvent.click(await screen.findByRole("button", { name: "Approve" })));

    expect(toast.error).toHaveBeenCalledWith(
      "The work item assignment changed. This approval remains pending. Check the current assignment before you request a new review.",
    );
    expect(decisionBody(workApproval, "approve")).toEqual({ resolved_by: "human:operator" });
    expect(fetchMock.mock.calls.filter(([url]) => String(url).startsWith(`${approvalsPath}?`))).toHaveLength(2);
    expect(screen.getByText(workApproval.approval_id)).toBeVisible();

    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Reject" })));
    expect(decisionRequests()[1][0]).toBe(`${approvalsPath}/${workApproval.approval_id}/reject`);
  });

  it("preserves the generic approval card and decision request", async () => {
    const generic: ControlPlaneApproval = {
      ...scheduledApproval,
      approval_id: "apr_01nkenpq800000000000000002",
      source_agent_id: "requirement-manager",
      requested_by: "requirement-manager",
      proposed_action: "Confirm REQ-041",
      reason: "Confirm the extracted requirement before handoff.",
      risk: "The scope needs review.",
      rollback_note: "Return the requirement to draft.",
      affected_resources: ["REQ-041"],
      artifact_links: ["https://example.test/requirements/REQ-041"],
      expires_at: null,
      metadata: { urgency: "normal" },
    };
    pending = [generic];
    renderInbox();

    expect(await screen.findByText(generic.proposed_action)).toBeVisible();
    expect(screen.getByText(generic.reason)).toBeVisible();
    expect(screen.getByRole("link")).toHaveAttribute("href", generic.artifact_links[0]);
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    expect(approveButton()).toBeEnabled();

    await act(async () => fireEvent.click(approveButton()));
    expect(decisionBody(generic, "approve")).toEqual({ resolved_by: "human:operator" });
  });
});
