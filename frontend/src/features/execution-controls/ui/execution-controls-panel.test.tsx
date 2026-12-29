import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { ControlPlaneAgentRun } from "@/entities/control-plane";
import { ApiClientError } from "@/lib/api/client";

const api = vi.hoisted(() => ({ requestExecutionControl: vi.fn(), recoverAbandonedExecution: vi.fn() }));
const useUnresolvedExecutions = vi.hoisted(() => vi.fn());
vi.mock("../api/execution-controls", () => api);
vi.mock("@/entities/control-plane", () => ({ useUnresolvedExecutions }));
import { ExecutionControlsPanel } from "./execution-controls-panel";
import { ExecutionRecoveryPanel } from "./execution-recovery-panel";

const run = (status: string, adapter_type: string): ControlPlaneAgentRun => ({
  run_id: "run-7", company_id: "company-2", status,
  metadata: { adapter_type },
} as unknown as ControlPlaneAgentRun);

describe("ExecutionControlsPanel", () => {
  beforeEach(() => { api.requestExecutionControl.mockReset().mockResolvedValue({ requested_action: "pause", state: "requested" }); });

  it("only offers controls for running process adapters and submits requested-state actions", async () => {
    const refresh = vi.fn();
    const { rerender } = render(<ExecutionControlsPanel run={run("succeeded", "process")} onRefresh={refresh} />);
    expect(screen.queryByRole("region", { name: "title" })).not.toBeInTheDocument();
    rerender(<ExecutionControlsPanel run={run("running", "process")} onRefresh={refresh} />);
    expect(screen.queryByRole("button", { name: "recover" })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("controlReason"), { target: { value: "operator review" } });
    fireEvent.click(screen.getByRole("button", { name: "pause" }));
    await waitFor(() => expect(api.requestExecutionControl).toHaveBeenCalledWith("run-7", {
      company_id: "company-2", action: "pause", reason: "operator review",
    }));
    expect(await screen.findByText(/requestMayNotBeApplied/)).toBeInTheDocument();
    expect(refresh).toHaveBeenCalledOnce();
  });

  it("does not offer unsupported HTTP or local-executor controls", () => {
    const { rerender } = render(<ExecutionControlsPanel run={run("running", "http")} onRefresh={vi.fn()} />);
    expect(screen.queryByRole("region", { name: "title" })).not.toBeInTheDocument();
    rerender(<ExecutionControlsPanel run={run("running", "codex_local")} onRefresh={vi.fn()} />);
    expect(screen.queryByRole("region", { name: "title" })).not.toBeInTheDocument();
  });

  it("surfaces access-denial errors for a supported process control", async () => {
    api.requestExecutionControl.mockRejectedValue(new Error("403 operator_scope_denied"));
    render(<ExecutionControlsPanel run={run("running", "process")} onRefresh={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("controlReason"), { target: { value: "review" } });
    fireEvent.click(screen.getByRole("button", { name: "terminate" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("403 operator_scope_denied");
  });
});

describe("ExecutionRecoveryPanel", () => {
  const lease = {
    run_id: "expired-run-from-another-work-item", resource_id: "resource-1", agent_id: "agent-1",
    state: "running", created_at: "2026-12-24T11:00:00Z", expires_at: "2026-12-24T12:00:00Z", expired: true,
  };
  const page = { items: [lease], next_cursor: lease.run_id };
  const mutate = vi.fn().mockResolvedValue(undefined);
  const props = { companyId: "company-2", unresolvedCount: 1, onRefresh: vi.fn() };
  const button = (name: string) => screen.getByRole("button", { name });
  const reason = () => screen.getByLabelText("recoveryReason");
  const reviewed = () => screen.getByRole("checkbox", { name: "effectsReviewed" });

  beforeEach(() => {
    mutate.mockClear();
    props.onRefresh.mockClear();
    useUnresolvedExecutions.mockReset().mockReturnValue({ data: page, isLoading: false, mutate });
    api.recoverAbandonedExecution.mockReset().mockResolvedValue({ run_id: lease.run_id, state: "failed", handoff: "operator_reviewed_retry" });
  });

  it("pages on demand and clears the review when paging or closing", () => {
    render(<ExecutionRecoveryPanel {...props} />);
    expect(useUnresolvedExecutions.mock.calls.every(([companyId]) => companyId == null)).toBe(true);
    expect(screen.queryByText(lease.run_id)).not.toBeInTheDocument();
    fireEvent.click(button("viewRecovery"));
    expect(useUnresolvedExecutions.mock.lastCall?.[0]).toBe(props.companyId);
    expect(screen.getByText(lease.run_id, { exact: true })).toBeVisible();
    fireEvent.click(button("reviewRun"));
    fireEvent.change(reason(), { target: { value: "draft" } });
    fireEvent.click(reviewed());
    fireEvent.click(button("nextPage"));
    expect(useUnresolvedExecutions.mock.lastCall?.[1]).toBe(lease.run_id);
    expect(screen.queryByLabelText("recoveryReason")).not.toBeInTheDocument();
    fireEvent.click(button("firstPage"));
    expect(useUnresolvedExecutions.mock.lastCall?.[1]).toBeUndefined();
    fireEvent.click(button("reviewRun"));
    expect(reason()).toHaveValue("");
    expect(reviewed()).not.toBeChecked();
    useUnresolvedExecutions.mockClear();
    fireEvent.click(button("hideRecovery"));
    expect(useUnresolvedExecutions.mock.calls.every(([companyId]) => companyId == null)).toBe(true);
    fireEvent.click(button("viewRecovery"));
    expect(screen.queryByLabelText("recoveryReason")).not.toBeInTheDocument();
  });

  it("recovers one explicitly reviewed eligible lease and keeps completion feedback", async () => {
    const unexpired = { ...lease, run_id: "unexpired-run", state: "recovery_required", expired: false };
    const orphaned = { ...lease, run_id: "orphaned-run", agent_id: null };
    useUnresolvedExecutions.mockReturnValue({ data: { ...page, items: [lease, unexpired, orphaned] }, mutate });
    const { rerender } = render(<ExecutionRecoveryPanel {...props} unresolvedCount={3} />);
    fireEvent.click(button("viewRecovery"));
    expect(screen.getByText(unexpired.run_id)).toBeVisible();
    expect(screen.getByText(orphaned.run_id)).toBeVisible();
    expect(screen.queryByLabelText("recoveryReason")).not.toBeInTheDocument();
    fireEvent.click(button("reviewRun"));
    fireEvent.change(reason(), { target: { value: " effects checked " } });
    expect(button("recover")).toBeDisabled();
    fireEvent.change(reason(), { target: { value: "   " } });
    fireEvent.click(reviewed());
    expect(button("recover")).toBeDisabled();
    fireEvent.change(reason(), { target: { value: " effects checked " } });
    const recover = button("recover");
    fireEvent.click(recover);
    fireEvent.click(recover);
    await waitFor(() => expect(props.onRefresh).toHaveBeenCalledOnce());
    expect(api.recoverAbandonedExecution).toHaveBeenCalledExactlyOnceWith(lease.run_id, {
      company_id: props.companyId, reason: "effects checked", effects_reconciled: true,
    });
    expect(mutate).toHaveBeenCalled();
    useUnresolvedExecutions.mockReturnValue({ data: { items: [], next_cursor: null }, mutate });
    rerender(<ExecutionRecoveryPanel {...props} unresolvedCount={0} />);
    expect(screen.queryByLabelText("recoveryReason")).not.toBeInTheDocument();
    expect(screen.getByText(/recoveryCompleted/)).toBeVisible();
  });

  it("clears earlier success when reviewing another run and keeps the settled row hidden", async () => {
    const second = { ...lease, run_id: "second-run" };
    useUnresolvedExecutions.mockReturnValue({ data: { items: [lease, second], next_cursor: null }, mutate });
    render(<ExecutionRecoveryPanel {...props} unresolvedCount={2} />);
    fireEvent.click(button("viewRecovery"));
    fireEvent.click(screen.getAllByRole("button", { name: "reviewRun" })[0]!);
    fireEvent.change(reason(), { target: { value: "first checked" } });
    fireEvent.click(reviewed());
    fireEvent.click(button("recover"));
    expect(await screen.findByRole("status")).toHaveTextContent("recoveryCompleted");

    api.recoverAbandonedExecution.mockRejectedValueOnce(new ApiClientError(403, "denied"));
    fireEvent.click(button("reviewRun"));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    fireEvent.change(reason(), { target: { value: "second checked" } });
    fireEvent.click(reviewed());
    fireEvent.click(button("recover"));
    expect(await screen.findByRole("alert")).toHaveTextContent("recoveryFailed");
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.queryByText(lease.run_id)).not.toBeInTheDocument();
    expect(screen.getByText(second.run_id)).toBeVisible();
  });

  it("limits the empty message to the current page after settling its last run", async () => {
    const first = { ...lease, run_id: "first-run" };
    useUnresolvedExecutions.mockImplementation((_, cursor) => ({
      data: cursor ? { items: [lease], next_cursor: null } : { items: [first], next_cursor: first.run_id },
      mutate,
    }));
    render(<ExecutionRecoveryPanel {...props} unresolvedCount={2} />);
    fireEvent.click(button("viewRecovery"));
    fireEvent.click(button("nextPage"));
    fireEvent.click(button("reviewRun"));
    fireEvent.change(reason(), { target: { value: "checked" } });
    fireEvent.click(reviewed());
    fireEvent.click(button("recover"));
    expect(await screen.findByRole("status")).toHaveTextContent("recoveryCompleted");
    expect(screen.getByText("noExecutionsOnPage")).toBeVisible();
    fireEvent.click(button("firstPage"));
    expect(screen.getByText(first.run_id)).toBeVisible();
  });

  describe.each([
    { outcome: "a matching receipt", denied: false },
    { outcome: "a second denial", denied: true },
  ])("fresh recovery returns $outcome", ({ denied }) => {
    it.each([
      ["denied", { denied: true }],
      ["unmatched receipt", { run_id: "another-run" }],
      ["wrong state", { state: "recovered" }],
      ["wrong handoff", { handoff: "queued" }],
      ["missing state", { state: undefined }],
      ["missing handoff", { handoff: undefined }],
    ] as const)("requires a fresh confirmation after %s", async (_, receiptOverrides) => {
      if ("denied" in receiptOverrides) {
        api.recoverAbandonedExecution.mockRejectedValueOnce(new ApiClientError(403, "private detail"));
      } else {
        api.recoverAbandonedExecution.mockResolvedValueOnce({
          run_id: lease.run_id,
          state: "failed",
          handoff: "operator_reviewed_retry",
          ...receiptOverrides,
        });
      }
      if (denied) {
        api.recoverAbandonedExecution.mockRejectedValueOnce(new ApiClientError(403, "private detail on retry"));
      }
      render(<ExecutionRecoveryPanel {...props} />);
      fireEvent.click(button("viewRecovery"));
      fireEvent.click(button("reviewRun"));
      fireEvent.change(reason(), { target: { value: "receiver checked" } });
      fireEvent.click(reviewed());
      fireEvent.click(button("recover"));
      expect(await screen.findByRole("alert")).toHaveTextContent("recoveryFailed");
      expect(screen.queryByText(/private detail|recoveryCompleted/)).not.toBeInTheDocument();
      expect(screen.queryByRole("status")).not.toBeInTheDocument();
      expect(screen.getByText(lease.run_id, { exact: true })).toBeVisible();
      expect(reviewed()).not.toBeChecked();
      expect(button("recover")).toBeDisabled();
      expect(api.recoverAbandonedExecution).toHaveBeenCalledExactlyOnceWith(lease.run_id, {
        company_id: props.companyId, reason: "receiver checked", effects_reconciled: true,
      });
      expect(mutate).not.toHaveBeenCalled();
      expect(props.onRefresh).not.toHaveBeenCalled();

      expect(reason()).toHaveValue("receiver checked");
      fireEvent.submit(reason().closest("form")!);
      expect(api.recoverAbandonedExecution).toHaveBeenCalledOnce();

      fireEvent.change(reason(), { target: { value: " effects checked again " } });
      fireEvent.click(reviewed());
      fireEvent.click(button("recover"));
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();

      if (denied) {
        expect(await screen.findByRole("alert")).toHaveTextContent("recoveryFailed");
        expect(screen.queryByText(/private detail/)).not.toBeInTheDocument();
        expect(screen.queryByRole("status")).not.toBeInTheDocument();
        expect(screen.getByText(lease.run_id, { exact: true })).toBeVisible();
        expect(reviewed()).not.toBeChecked();
        expect(button("recover")).toBeDisabled();
        expect(mutate).not.toHaveBeenCalled();
        expect(props.onRefresh).not.toHaveBeenCalled();
      } else {
        expect(await screen.findByRole("status")).toHaveTextContent("recoveryCompleted");
        expect(screen.queryByText(lease.run_id, { exact: true })).not.toBeInTheDocument();
        expect(screen.queryByLabelText("recoveryReason")).not.toBeInTheDocument();
        expect(mutate).toHaveBeenCalledOnce();
        expect(props.onRefresh).toHaveBeenCalledOnce();
      }
      expect(api.recoverAbandonedExecution).toHaveBeenCalledTimes(2);
      expect(api.recoverAbandonedExecution).toHaveBeenNthCalledWith(2, lease.run_id, {
        company_id: props.companyId, reason: "effects checked again", effects_reconciled: true,
      });
    });
  });

  it("clears the draft on selection changes and when the new selection loses eligibility", () => {
    const second = { ...lease, run_id: "expired-run-2" };
    useUnresolvedExecutions.mockReturnValue({ data: { ...page, items: [lease, second] }, mutate });
    const { rerender } = render(<ExecutionRecoveryPanel {...props} />);
    fireEvent.click(button("viewRecovery"));
    fireEvent.click(screen.getAllByRole("button", { name: "reviewRun" })[0]);
    fireEvent.change(reason(), { target: { value: "first review" } });
    fireEvent.click(reviewed());
    fireEvent.click(screen.getAllByRole("button", { name: "reviewRun" })[1]);
    expect(reason()).toHaveValue("");
    expect(reviewed()).not.toBeChecked();
    useUnresolvedExecutions.mockReturnValue({ data: { ...page, items: [lease, { ...second, agent_id: null }] }, mutate });
    rerender(<ExecutionRecoveryPanel {...props} />);
    expect(screen.queryByLabelText("recoveryReason")).not.toBeInTheDocument();
  });

  it.each([
    ["404", new ApiClientError(404, "private error detail"), run("running", "process"), true],
    ["405", new ApiClientError(405, "private error detail"), run("running", "process"), true],
    ["403", new ApiClientError(403, "private error detail"), run("running", "process"), false],
    ["transport error", new Error("private error detail"), run("running", "process"), false],
    ["HTTP adapter", new ApiClientError(404, "private error detail"), run("running", "http"), false],
    ["other company", new ApiClientError(404, "private error detail"), { ...run("running", "process"), company_id: "company-9" }, false],
  ] as const)("clears stale review state after %s and offers only an eligible fallback", (_, error, activeRun, fallback) => {
    const panel = <ExecutionRecoveryPanel {...props} activeRun={activeRun} />;
    const { rerender } = render(panel);
    fireEvent.click(button("viewRecovery"));
    fireEvent.click(button("reviewRun"));
    fireEvent.change(reason(), { target: { value: "previous review" } });
    fireEvent.click(reviewed());
    useUnresolvedExecutions.mockReturnValue({ data: page, error, isLoading: false, mutate });
    rerender(<ExecutionRecoveryPanel {...props} activeRun={activeRun} />);
    expect(screen.queryByText(lease.run_id)).not.toBeInTheDocument();
    expect(screen.queryByLabelText("recoveryReason")).not.toBeInTheDocument();
    expect(screen.queryByText(/private error detail/)).not.toBeInTheDocument();
    if (fallback) {
      fireEvent.click(button("reviewRun"));
      expect(reason()).toHaveValue("");
      expect(reviewed()).not.toBeChecked();
    } else {
      expect(screen.queryByRole("button", { name: "reviewRun" })).not.toBeInTheDocument();
    }
    expect(api.recoverAbandonedExecution).not.toHaveBeenCalled();
  });
});
