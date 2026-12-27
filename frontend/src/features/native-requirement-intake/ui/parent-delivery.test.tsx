import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ParentDelivery, ParentDeliveryScope } from "@/entities/control-plane";

import { ParentDeliveryReview } from "./parent-delivery";

const scope = {
  company_id: "company-a",
  goal_id: "goal-a",
  work_item_id: "work-a",
  intake_run_id: "intake-a",
  parent_wp_id: 902,
};
const approved: ParentDelivery = {
  ...scope,
  status: "ready_for_release",
  delivery_run_id: null,
  wbs_approval_id: "approval-a",
  dev_handoff_event_id: null,
  child_wp_ids: [],
  children: [],
  evidence_artifact_id: null,
  evidence_artifact_hash: null,
};
const released: ParentDelivery = { ...approved, status: "released", delivery_run_id: "delivery-a" };
const ready: ParentDelivery = { ...released, status: "ready_to_complete" };
const artifactId = "artifact-a";
const artifactHash = "a".repeat(64);
const completed: ParentDelivery = {
  ...ready,
  status: "completed",
  evidence_artifact_id: artifactId,
  evidence_artifact_hash: artifactHash,
};

const fetchMock = vi.fn<typeof fetch>();

function button(name: string) {
  return screen.getByRole("button", { name });
}

async function loadCommand(command: "start" | "complete") {
  fireEvent.click(button("refresh"));
  return screen.findByRole("button", { name: command });
}

function expectRequests(...requests: [ParentDeliveryScope, "read" | "start" | "complete"][]) {
  expect(fetchMock.mock.calls.map(([url, init]) => {
    const request = new URL(String(url), "http://localhost");
    return {
      path: request.pathname,
      method: init?.method ?? "GET",
      query: Object.fromEntries(request.searchParams),
      body: init?.body == null ? null : JSON.parse(String(init.body)),
    };
  })).toEqual(requests.map(([requestedScope, command]) => {
    const path = `/api/operator/control-plane/work-items/${requestedScope.work_item_id}/delivery`;
    const selectors = {
      company_id: requestedScope.company_id,
      intake_run_id: requestedScope.intake_run_id,
      parent_wp_id: requestedScope.parent_wp_id,
    };
    return command === "read"
      ? { path, method: "GET", query: { ...selectors, parent_wp_id: String(selectors.parent_wp_id) }, body: null }
      : { path: `${path}/${command}`, method: "POST", query: {}, body: selectors };
  }));
}

beforeEach(() => {
  fetchMock.mockReset().mockImplementation(async () => Response.json({}, { status: 404 }));
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => vi.unstubAllGlobals());

describe("ParentDeliveryReview", () => {
  it("shows a successful start from its command response", async () => {
    fetchMock.mockResolvedValueOnce(Response.json(approved)).mockResolvedValueOnce(Response.json(released));
    render(<ParentDeliveryReview scope={scope} onSelectEvidence={vi.fn()} />);

    fireEvent.click(await loadCommand("start"));

    expect(await screen.findByText("released")).toBeVisible();
    expectRequests([scope, "read"], [scope, "start"]);
  });

  it.each(["network", "unreadable", 408, 502] as const)("reads scoped progress after an ambiguous start response (%s)", async (failure) => {
    fetchMock.mockResolvedValueOnce(Response.json(approved));
    if (failure === "network") {
      fetchMock.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    } else if (failure === "unreadable") {
      fetchMock.mockResolvedValueOnce(new Response("incomplete"));
    } else {
      fetchMock.mockResolvedValueOnce(Response.json({}, { status: failure }));
    }
    fetchMock.mockResolvedValueOnce(Response.json(released));
    render(<ParentDeliveryReview scope={scope} onSelectEvidence={vi.fn()} />);

    fireEvent.click(await loadCommand("start"));

    expect(await screen.findByText("released")).toBeVisible();
    expectRequests([scope, "read"], [scope, "start"], [scope, "read"]);
  });

  it.each([
    { failure: "denial", response: () => Response.json({}, { status: 403 }) },
    { failure: "denial with a null body", response: () => Response.json(null, { status: 403 }) },
    { failure: "conflict", response: () => Response.json({}, { status: 409 }) },
    { failure: "invalid input", response: () => Response.json({}, { status: 422 }) },
    { failure: "invalid delivery", response: () => Response.json({ ...released, status: "invalid" }) },
    { failure: "wrong scope", response: () => Response.json({ ...released, goal_id: "goal-b" }) },
  ])("reports an unavailable start after $failure", async ({ response }) => {
    fetchMock.mockResolvedValueOnce(Response.json(approved)).mockResolvedValueOnce(response());
    render(<ParentDeliveryReview scope={scope} onSelectEvidence={vi.fn()} />);

    fireEvent.click(await loadCommand("start"));

    expect(await screen.findByRole("alert")).toHaveTextContent("unavailable");
    expect(screen.queryByText("released")).not.toBeInTheDocument();
    expectRequests([scope, "read"], [scope, "start"]);
  });

  it("requires a manual refresh when start readback reports approval and a reserved run", async () => {
    fetchMock.mockResolvedValueOnce(Response.json(approved))
      .mockResolvedValueOnce(Response.json({}, { status: 502 }))
      .mockResolvedValueOnce(Response.json({ ...approved, delivery_run_id: released.delivery_run_id }))
      .mockResolvedValueOnce(Response.json(released));
    render(<ParentDeliveryReview scope={scope} onSelectEvidence={vi.fn()} />);

    fireEvent.click(await loadCommand("start"));

    await waitFor(() => expect(button("refresh")).toBeEnabled());
    expect(screen.queryByRole("button", { name: "start" })?.matches(":enabled")).not.toBe(true);
    expectRequests([scope, "read"], [scope, "start"], [scope, "read"]);

    fireEvent.click(button("refresh"));

    expect(await screen.findByText("released")).toBeVisible();
    expectRequests([scope, "read"], [scope, "start"], [scope, "read"], [scope, "read"]);
  });

  it("opens the matching run and artifact recovered after a lost complete response", async () => {
    fetchMock.mockResolvedValueOnce(Response.json(ready))
      .mockResolvedValueOnce(Response.json({}, { status: 502 }))
      .mockResolvedValueOnce(Response.json(completed));
    const onSelectEvidence = vi.fn();
    render(<ParentDeliveryReview scope={scope} onSelectEvidence={onSelectEvidence} />);

    fireEvent.click(await loadCommand("complete"));

    fireEvent.click(await screen.findByRole("button", { name: "openEvidence" }));
    expect(screen.getByText("completed")).toBeVisible();
    expect(screen.getByText(artifactId)).toBeVisible();
    expect(screen.getByText(artifactHash)).toBeVisible();
    expect(onSelectEvidence).toHaveBeenCalledExactlyOnceWith(ready.delivery_run_id);
    expectRequests([scope, "read"], [scope, "complete"], [scope, "read"]);
  });

  it.each([
    { delivery_run_id: "delivery-b" },
    { wbs_approval_id: "approval-b" },
  ])("rejects a complete reply for another run or approval (%o)", async (changes) => {
    fetchMock.mockResolvedValueOnce(Response.json(ready))
      .mockResolvedValueOnce(Response.json({ ...completed, ...changes }));
    render(<ParentDeliveryReview scope={scope} onSelectEvidence={vi.fn()} />);

    fireEvent.click(await loadCommand("complete"));

    expect(await screen.findByRole("alert")).toHaveTextContent("unconfirmed");
    expect(screen.queryByRole("button", { name: "openEvidence" })).not.toBeInTheDocument();
    expectRequests([scope, "read"], [scope, "complete"]);
  });

  it.each([
    { reason: "different run", changes: { delivery_run_id: "delivery-b" } },
    { reason: "different approval", changes: { wbs_approval_id: "approval-b" } },
    { reason: "different scope", changes: { company_id: "company-b" } },
    { reason: "unfinished status", changes: { status: "ready_to_complete" } },
    { reason: "missing artifact ID", changes: { evidence_artifact_id: null } },
    { reason: "missing artifact hash", changes: { evidence_artifact_hash: null } },
  ])("withholds evidence from complete readback with $reason", async ({ changes }) => {
    fetchMock.mockResolvedValueOnce(Response.json(ready))
      .mockResolvedValueOnce(Response.json({}, { status: 502 }))
      .mockResolvedValueOnce(Response.json({ ...completed, ...changes }));
    render(<ParentDeliveryReview scope={scope} onSelectEvidence={vi.fn()} />);

    fireEvent.click(await loadCommand("complete"));

    expect(await screen.findByRole("alert")).toHaveTextContent("unconfirmed");
    expect(screen.queryByRole("button", { name: "openEvidence" })).not.toBeInTheDocument();
    expect(screen.queryByText(artifactId)).not.toBeInTheDocument();
    expect(screen.queryByText(artifactHash)).not.toBeInTheDocument();
    expectRequests([scope, "read"], [scope, "complete"], [scope, "read"]);
  });

  it("ignores a late complete readback after the company scope changes", async () => {
    const pending = Promise.withResolvers<Response>();
    const nextScope = { ...scope, company_id: "company-b" };
    fetchMock.mockResolvedValueOnce(Response.json(ready))
      .mockResolvedValueOnce(Response.json({}, { status: 502 }))
      .mockReturnValueOnce(pending.promise)
      .mockResolvedValueOnce(Response.json({ ...approved, ...nextScope, status: "pending_approval" }));
    const onSelectEvidence = vi.fn();
    const { rerender } = render(<ParentDeliveryReview scope={scope} onSelectEvidence={onSelectEvidence} />);

    fireEvent.click(await loadCommand("complete"));
    await waitFor(() => expectRequests([scope, "read"], [scope, "complete"], [scope, "read"]));
    rerender(<ParentDeliveryReview scope={nextScope} onSelectEvidence={onSelectEvidence} />);
    await act(async () => pending.resolve(Response.json(completed)));

    expect(screen.queryByRole("button", { name: "openEvidence" })).not.toBeInTheDocument();
    expect(screen.queryByText(artifactId)).not.toBeInTheDocument();
    fireEvent.click(button("refresh"));

    expect(await screen.findByText("pending_approval")).toBeVisible();
    expectRequests([scope, "read"], [scope, "complete"], [scope, "read"], [nextScope, "read"]);
  });
});
