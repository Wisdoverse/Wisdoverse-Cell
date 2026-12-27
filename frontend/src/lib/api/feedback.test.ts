import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { batchConfirm, batchReject } from "./feedback";

const ids = ["req-a", "req-b"];
const first = { requirement_id: ids[0], success: true };
const second = { requirement_id: ids[1], success: false };
const receipt = { total: 2, succeeded: 1, failed: 1, results: [first, second] };
const mockFetch = vi.fn<typeof fetch>();

beforeEach(() => {
  vi.stubGlobal("fetch", mockFetch.mockReset());
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe.each([
  ["confirm", () => batchConfirm(ids), { confirmed_by: "user" }],
  ["reject", () => batchReject(ids, "  Out of scope  "), { rejected_by: "user", reason: "Out of scope" }],
] as const)("%s batch receipt", (action, submit, decision) => {
  afterEach(() => {
    expect(mockFetch).toHaveBeenCalledTimes(1);
    const [url, options] = mockFetch.mock.calls[0];
    expect(url).toMatch(new RegExp(`/requirements/batch/${action}$`));
    expect(options?.method).toBe("POST");
    expect(JSON.parse(String(options?.body))).toEqual({ requirement_ids: ids, ...decision });
  });

  describe.each([ids, [...ids].reverse()])("result order %s, %s", (firstId, secondId) => {
    it.each([[true, true, 2, 0], [true, false, 1, 1], [false, true, 1, 1], [false, false, 0, 2]] as const)(
      "accepts results %s and %s", async (firstSuccess, secondSuccess, succeeded, failed) => {
        const results = [
          { requirement_id: firstId, success: firstSuccess, error: firstSuccess ? null : "Conflict" },
          { requirement_id: secondId, success: secondSuccess },
        ];
        const response = { total: 2, succeeded, failed, results };
        mockFetch.mockResolvedValueOnce(Response.json(response));
        await expect(submit()).resolves.toEqual(response);
      },
    );
  });

  it.each([
    ["duplicate ID", { results: [first, { ...second, requirement_id: ids[0] }] }],
    ["missing ID", { results: [first] }],
    ["unrequested ID", { results: [first, { ...second, requirement_id: "req-other" }] }],
    ["wrong result type", { results: [first, { ...second, success: "false" }] }],
    ["wrong total", { total: 1, failed: 0, results: [first] }],
    ["wrong success count", { succeeded: 2, failed: 0 }],
    ["wrong failure count", { failed: 0 }],
    ["wrong count type", { succeeded: "1" }],
  ] as const)("rejects a receipt with %s", async (_name, patch) => {
    mockFetch.mockResolvedValueOnce(Response.json({ ...receipt, ...patch }));
    await expect(submit()).rejects.toThrow("Invalid batch decision response");
  });

  it("propagates a network failure", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const error = new TypeError("Network failure");
    mockFetch.mockRejectedValueOnce(error);
    await expect(submit()).rejects.toBe(error);
  });
});
