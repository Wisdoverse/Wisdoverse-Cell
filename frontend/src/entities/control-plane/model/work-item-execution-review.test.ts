import { describe, expect, it } from "vitest";

import { readApprovedWork, selectWorkItemExecutionReview, type ControlPlaneApproval } from "@/entities/control-plane";

const scope = { company_id: "company", work_item_id: "work" };
const owner = { owner_agent_id: "owner-agent", owner_user_id: "current-user" };
const item = { ...scope, ...owner };
const key = "execution-key";
const review = {
  ...scope,
  source_agent_id: owner.owner_agent_id,
  created_at: "2026-05-01T10:12:00.000001+00:00",
  status: "approved" as ControlPlaneApproval["status"],
  metadata: { execution_key: key, execution_work_owner: owner },
};

it("rejects ambiguous or invalid link segments before a work lookup", () => {
  const valid = "a".repeat(48);
  expect(readApprovedWork("goal-1", "work_1", valid)).toEqual({ goalId: "goal-1", workItemId: "work_1", approvalId: valid });
  for (const bad of [undefined, "", " ", "a/b", "..", "a?", [valid], [valid, valid], valid + "a"]) {
    expect(readApprovedWork(bad, valid, valid)).toBeUndefined();
    expect(readApprovedWork(valid, bad, valid)).toBeUndefined();
    expect(readApprovedWork(valid, valid, bad)).toBeUndefined();
  }
});

describe("selectWorkItemExecutionReview", () => {
  it("uses only the approval named by the inbox after checking the whole history", () => {
    const target = { goalId: "goal", workItemId: scope.work_item_id, approvalId: "chosen" };
    const chosen = {
      ...review,
      approval_id: target.approvalId,
      goal_id: target.goalId,
      metadata: { ...review.metadata, execution_namespace: "work_item_run" },
    };
    const other = { ...chosen, approval_id: "other", metadata: { ...chosen.metadata, execution_key: "other-key" } };
    const newer = { ...chosen, approval_id: "newer", created_at: "2026-05-01T10:12:01Z" };
    const selected = (...rows: typeof chosen[]) => selectWorkItemExecutionReview(item, rows, target).approvedExecutionKey;
    expect(selected(other, chosen)).toBe(key);
    expect(selected(chosen, other)).toBe(key);
    expect(selected(other)).toBeUndefined();
    for (const invalid of [
      { ...chosen, goal_id: "elsewhere" },
      { ...chosen, company_id: "different" },
      { ...chosen, source_agent_id: "former-owner" },
      { ...chosen, metadata: { ...chosen.metadata, execution_namespace: "manual_wakeup" } },
      { ...chosen, metadata: { ...chosen.metadata, consumed_execution_id: "done" } },
    ]) expect(selected(other, invalid)).toBeUndefined();
    for (const conflict of [newer, { ...chosen, approval_id: "tie" }]) {
      expect(selected(chosen, conflict, other)).toBeUndefined();
      expect(selected(other, conflict, chosen)).toBeUndefined();
    }
  });

  it("requires the current owner to be the executor and match the reviewed owner pair", () => {
    const explicit = { ...review, source_agent_id: "other-executor" };
    expect(selectWorkItemExecutionReview(item, [review]).approvedExecutionKey).toBe(key);
    expect(selectWorkItemExecutionReview(item, [explicit]).approvedExecutionKey).toBeUndefined();
    expect(selectWorkItemExecutionReview(item, [{
      ...review, metadata: { ...review.metadata, execution_work_owner: { ...owner, owner_agent_id: "other-owner" } },
    }]).approvedExecutionKey).toBeUndefined();
    expect(selectWorkItemExecutionReview({ ...item, owner_agent_id: null }, [explicit])
      .approvedExecutionKey).toBeUndefined();
    const noOwner = { owner_agent_id: null, owner_user_id: null };
    expect(selectWorkItemExecutionReview({ ...item, ...noOwner }, [{
      ...explicit, metadata: { execution_key: key, execution_work_owner: noOwner },
    }]).approvedExecutionKey).toBeUndefined();
  });

  it.each([null, {}, { owner_agent_id: owner.owner_agent_id }, { owner_user_id: null }, {
    ...owner, owner_user_id: "previous-user",
  }])("rejects an incomplete or conflicting dedicated owner even with a matching legacy snapshot (%j)", (snapshot) => {
    const metadata = {
      execution_key: key,
      execution_work_owner: snapshot,
      reviewed_parameters: { work_item: item },
    };
    expect(selectWorkItemExecutionReview(item, [{ ...review, metadata }]).approvedExecutionKey).toBeUndefined();
  });

  it("requires explicit null in the dedicated owner snapshot", () => {
    const agentOnly = { owner_agent_id: owner.owner_agent_id };
    const withoutUser = { ...item, owner_user_id: null };
    const metadata = { execution_key: key, execution_work_owner: agentOnly };
    expect(selectWorkItemExecutionReview(withoutUser, [{ ...review, metadata }]).approvedExecutionKey).toBeUndefined();
    expect(selectWorkItemExecutionReview(withoutUser, [{
      ...review, metadata: { ...metadata, execution_work_owner: { ...agentOnly, owner_user_id: null } },
    }]).approvedExecutionKey).toBe(key);
  });

  it("uses the dedicated owner when the reviewed parameters were clipped", () => {
    const metadata = { ...review.metadata, reviewed_parameters: { _truncated_items: 1 } };
    expect(selectWorkItemExecutionReview(item, [{ ...review, metadata }]).approvedExecutionKey).toBe(key);
  });

  it.each(["[REDACTED]", "https://[REDACTED]@example.invalid/", "[REDACTED_URL]"])("rejects redacted owner values (%s)", (ownerUserId) => {
    const redactedOwner = { ...owner, owner_user_id: ownerUserId };
    const metadata = { execution_key: key, execution_work_owner: redactedOwner };
    expect(selectWorkItemExecutionReview({ ...item, ...redactedOwner }, [{ ...review, metadata }])
      .approvedExecutionKey).toBeUndefined();
  });

  it("uses legacy owner snapshots only in their company and work scope", () => {
    for (const [snapshot, expected] of [
      [item, key],
      [{ ...item, company_id: "other-company" }, undefined],
      [{ ...item, work_item_id: "other-work" }, undefined],
      [{ ...item, owner_agent_id: "other-owner" }, undefined],
      [{ ...item, owner_user_id: "previous-user" }, undefined],
    ] as const) {
      const metadata = { execution_key: key, reviewed_parameters: { work_item: snapshot } };
      expect(selectWorkItemExecutionReview(item, [{ ...review, metadata }]).approvedExecutionKey).toBe(expected);
    }
  });

  it("supports a legacy snapshot without a user only when the current user is null", () => {
    const work_item = { ...scope, owner_agent_id: owner.owner_agent_id };
    const metadata = { execution_key: key, reviewed_parameters: { work_item } };
    expect(selectWorkItemExecutionReview(item, [{ ...review, metadata }]).approvedExecutionKey).toBeUndefined();
    expect(selectWorkItemExecutionReview({ ...item, owner_user_id: null }, [{ ...review, metadata }])
      .approvedExecutionKey).toBe(key);
  });

  it("limits key-only approval compatibility to the current agent and an unassigned user", () => {
    const withoutUser = { ...item, owner_user_id: null };
    const keyOnly = { ...review, metadata: { execution_key: key } };
    expect(selectWorkItemExecutionReview(withoutUser, [keyOnly]).approvedExecutionKey).toBe(key);
    expect(selectWorkItemExecutionReview(item, [keyOnly]).approvedExecutionKey).toBeUndefined();
    const explicit = { ...keyOnly, source_agent_id: "other-executor" };
    expect(selectWorkItemExecutionReview(withoutUser, [explicit])
      .approvedExecutionKey).toBeUndefined();
    for (const reviewed_parameters of [null, "[TRUNCATED]", {}, { _truncated_items: 1 }, { work_item: null }]) {
      expect(selectWorkItemExecutionReview(withoutUser, [{
        ...keyOnly, metadata: { execution_key: key, reviewed_parameters },
      }]).approvedExecutionKey).toBeUndefined();
    }
  });

  it.each(["pending", "rejected", "approved"] as const)("lets a newer review from another executor supersede an older approval (%s)", (status) => {
    const newer = { ...review, source_agent_id: "other-executor", status, created_at: "2026-05-01T10:12:00.000002Z" };
    for (const rows of [[review, newer], [newer, review]]) {
      const result = selectWorkItemExecutionReview(item, rows);
      expect(result.approvedExecutionKey).toBeUndefined();
      expect(result.blockedExecutionKeys.has(key)).toBe(true);
    }
  });

  it("lets a newer review scoped to a different owner supersede an older approval", () => {
    const newOwner = { ...owner, owner_user_id: "other-user" };
    const newer = {
      ...review,
      created_at: "2026-05-01T10:13:00Z",
      metadata: { ...review.metadata, execution_work_owner: newOwner },
    };
    expect(selectWorkItemExecutionReview(item, [review, newer]).approvedExecutionKey).toBeUndefined();
    expect(selectWorkItemExecutionReview({ ...item, ...newOwner }, [review, newer]).approvedExecutionKey).toBe(key);
  });

  it("blocks a key when reviews with different statuses or owners share its latest timestamp", () => {
    const sameTime = { ...review, created_at: "2026-05-01T10:12:00.000001Z" };
    const conflictingStatus = { ...sameTime, status: "rejected" as const };
    const conflictingOwner = {
      ...sameTime,
      metadata: { ...review.metadata, execution_work_owner: { ...owner, owner_user_id: "other-user" } },
    };
    for (const other of [conflictingStatus, conflictingOwner]) {
      for (const rows of [[review, other], [other, review]]) {
        const result = selectWorkItemExecutionReview(item, rows);
        expect(result.approvedExecutionKey).toBeUndefined();
        expect(result.blockedExecutionKeys.has(key)).toBe(true);
      }
    }
  });

  it("accepts a strictly newer approval after an older tie", () => {
    const tied = { ...review, status: "pending" as const };
    const newer = { ...review, created_at: "2026-05-01T10:12:00.000002Z" };
    for (const rows of [[review, tied, newer], [newer, tied, review]]) {
      const result = selectWorkItemExecutionReview(item, rows);
      expect(result.approvedExecutionKey).toBe(key);
      expect(result.blockedExecutionKeys.has(key)).toBe(false);
    }
  });

  it("blocks a key with an invalid timestamp regardless of review order", () => {
    const invalid = { ...review, created_at: "invalid" };
    for (const rows of [[invalid], [review, invalid], [invalid, review]]) {
      const result = selectWorkItemExecutionReview(item, rows);
      expect(result.approvedExecutionKey).toBeUndefined();
      expect(result.blockedExecutionKeys.has(key)).toBe(true);
    }
    const unrelated = { ...invalid, work_item_id: "other-work" };
    expect(selectWorkItemExecutionReview(item, [review, unrelated]).approvedExecutionKey).toBe(key);
  });

  it.each([key, undefined])("ignores a manual wakeup approval with execution key %s", (execution_key) => {
    const metadata = { execution_key, execution_work_owner: owner, execution_namespace: "manual_wakeup" };
    const result = selectWorkItemExecutionReview(item, [{ ...review, metadata }]);
    expect(result.approvedExecutionKey).toBeUndefined();
    expect(result.approvedWithoutKey).toBe(false);
    expect(result.blockedExecutionKeys.size).toBe(0);
  });

  it.each([
    { status: "rejected", consumed: false },
    { status: "approved", consumed: true },
  ] as const)("keeps a work-item approval when a newer manual wakeup review shares its key ($status, consumed $consumed)", ({ status, consumed }) => {
    const workItemRun = { ...review, metadata: { ...review.metadata, execution_namespace: "work_item_run" } };
    const manualWakeup = {
      ...review,
      status,
      created_at: "2026-05-01T10:12:00.000002Z",
      metadata: {
        ...review.metadata,
        execution_namespace: "manual_wakeup",
        ...(consumed ? { consumed_execution_id: "used" } : {}),
      },
    };
    for (const rows of [[workItemRun, manualWakeup], [manualWakeup, workItemRun]]) {
      const result = selectWorkItemExecutionReview(item, rows);
      expect(result.approvedExecutionKey).toBe(key);
      expect(result.approvedWithoutKey).toBe(false);
      expect(result.blockedExecutionKeys.has(key)).toBe(false);
    }
  });

  it("checks consumption across executors within the work scope", () => {
    const consumed = {
      ...review,
      source_agent_id: "other-executor",
      created_at: "2026-05-01T10:10:00Z",
      metadata: { ...review.metadata, consumed_execution_id: "used" },
    };
    const result = selectWorkItemExecutionReview(item, [review, consumed]);
    expect(result.approvedExecutionKey).toBeUndefined();
    expect(result.blockedExecutionKeys.has(key)).toBe(true);

    const unrelated = [review, { ...consumed, company_id: "other-company" }, { ...consumed, work_item_id: "other-work" }];
    expect(selectWorkItemExecutionReview(item, unrelated).approvedExecutionKey).toBe(key);
    expect(selectWorkItemExecutionReview(item, unrelated).blockedExecutionKeys.has(key)).toBe(false);
  });

  it("reports a missing key only for an unconsumed approval that matches the owner and executor", () => {
    const missingKey = { ...review, metadata: { execution_work_owner: owner } };
    const result = selectWorkItemExecutionReview(item, [missingKey]);
    expect(result.approvedWithoutKey).toBe(true);
    expect(result.approvedExecutionKey).toBeUndefined();
    expect(selectWorkItemExecutionReview({ ...item, owner_user_id: null }, [missingKey]).approvedWithoutKey).toBe(false);
    expect(selectWorkItemExecutionReview(item, [{
      ...missingKey, metadata: { ...missingKey.metadata, consumed_execution_id: null },
    }]).approvedWithoutKey).toBe(false);
  });
});
