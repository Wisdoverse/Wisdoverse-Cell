import { NextRequest } from "next/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

const authMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/auth/config", () => ({ auth: authMock }));

import { GET, POST, PUT } from "./route";

const url = "http://web:3000/api/operator/requirements/req_native";
const origin = "https://desk.example.test";
const reviewQuery = "control_plane_run_id=run_native&goal_id=goal_native&work_item_id=work_native";
const binding = { control_plane_run_id: "run_native", native_request_hash: "b".repeat(64) };

const context = (action: string, id = "req_native") =>
  ({ params: Promise.resolve({ id, action }) });

function handoff(body: unknown = { native_intake: binding }, originHeader = origin) {
  return new NextRequest(url + "/delivery-handoff", {
    method: "POST",
    headers: {
      origin: originHeader,
      "content-type": "application/json",
      "Idempotency-Key": "caller-key",
      "X-Internal-Key": "caller-key",
      "X-Control-Plane-Operator-Token": "caller-token",
    },
    body: JSON.stringify(body),
  });
}

describe("native requirement operator proxy", () => {
  beforeEach(() => {
    vi.stubEnv("AUTH_URL", origin);
    vi.stubEnv("CONTROL_PLANE_API_BASE_URL", "http://ai-core:8000/api/v1");
    vi.stubEnv("CONTROL_PLANE_OPERATOR_TOKEN", "operator-secret");
    vi.stubEnv("CONTROL_PLANE_INTERNAL_KEY", "internal-secret");
    vi.stubEnv("PM_API_KEY", "server-api-key");
    authMock.mockReset().mockResolvedValue({ user: { role: "admin" } });
    vi.stubGlobal("fetch", vi.fn().mockImplementation(
      async () => Response.json({ status: "confirmed" }),
    ));
  });

  it("forwards the exact scoped GET using server credentials", async () => {
    const response = await GET(
      new NextRequest(url + "/delivery-review?" + reviewQuery),
      context("delivery-review"),
    );
    expect(response.status).toBe(200);
    const [target, init] = vi.mocked(fetch).mock.calls[0];
    expect(String(target)).toBe("http://ai-core:8000/api/v1/requirements/req_native/delivery-review?" + reviewQuery);
    const headers = new Headers(init?.headers);
    expect(headers.get("X-Control-Plane-Operator-Token")).toBe("operator-secret");
    expect(headers.get("X-Internal-Key")).toBe("internal-secret");
    expect(headers.get("X-API-Key")).toBe("server-api-key");
  });

  it.each(["", reviewQuery + "&goal_id=alternate", reviewQuery + "&extra=flag"])(
    "rejects a partial, duplicate, or unrelated review query", async (query) => {
      const response = await GET(
        new NextRequest(url + "/delivery-review?" + query),
        context("delivery-review"),
      );
      expect(response.status).toBe(422);
      expect(fetch).not.toHaveBeenCalled();
    },
  );

  it("limits the exposed URL and method to the three native delivery actions", async () => {
    expect((await GET(new NextRequest(url + "/confirm"), context("confirm"))).status).toBe(404);
    expect((await POST(handoff(), context("delivery-review"))).status).toBe(404);
    expect((await POST(handoff(), context("delivery-handoff", "../req_native"))).status).toBe(404);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("enforces board admin authorization and the configured public write origin", async () => {
    authMock.mockResolvedValue({ user: { role: "viewer" } });
    expect((await POST(handoff(), context("delivery-handoff"))).status).toBe(403);
    authMock.mockResolvedValue({ user: { role: "admin" } });
    expect((await POST(handoff(undefined, "http://web:3000"), context("delivery-handoff"))).status).toBe(403);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("rejects legacy or malformed handoffs before they reach the operator upstream", async () => {
    expect((await POST(handoff({}), context("delivery-handoff"))).status).toBe(422);
    expect((await POST(handoff({ native_intake: { ...binding, native_request_hash: "wrong" } }), context("delivery-handoff"))).status).toBe(422);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("forwards only a same-origin, scope-bound native confirmation", async () => {
    const command = {
      company_id: "cmp_native", goal_id: "goal_native", work_item_id: "work_native",
      requirement_hash: "a".repeat(64), native_intake: binding,
    };
    const confirm = (action: string, requestOrigin: string) => new NextRequest(url + "/" + action, {
      method: "PUT", headers: { origin: requestOrigin, "Content-Type": "application/json" },
      body: JSON.stringify(command),
    });

    expect((await PUT(confirm("confirm", origin), context("confirm"))).status).toBe(404);
    expect((await PUT(confirm("delivery-confirm", "https://other.example.test"), context("delivery-confirm"))).status).toBe(403);
    expect(fetch).not.toHaveBeenCalled();
    const response = await PUT(confirm("delivery-confirm", origin), context("delivery-confirm"));
    expect(response.status).toBe(200);
    const [target, init] = vi.mocked(fetch).mock.calls[0];
    expect(String(target)).toBe("http://ai-core:8000/api/v1/requirements/req_native/delivery-confirm");
    expect(init?.method).toBe("PUT");
    expect(new Headers(init?.headers).get("X-Internal-Key")).toBe("internal-secret");
    expect(JSON.parse(new TextDecoder().decode(init?.body as ArrayBuffer))).toEqual(command);
  });

  it("sets the stable idempotency key and preserves backend scope denial", async () => {
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ detail: "operator_scope_denied" }, { status: 403 }));
    const response = await POST(handoff(), context("delivery-handoff"));
    expect(response.status).toBe(403);
    expect(await response.json()).toEqual({ detail: "operator_scope_denied" });
    const [target, init] = vi.mocked(fetch).mock.calls[0];
    expect(String(target)).toBe("http://ai-core:8000/api/v1/requirements/req_native/delivery-handoff");
    const headers = new Headers(init?.headers);
    expect(headers.get("Idempotency-Key")).toBe("requirement-delivery:req_native");
    expect(headers.get("X-Internal-Key")).toBe("internal-secret");
    expect(headers.get("X-Control-Plane-Operator-Token")).toBe("operator-secret");
    expect(JSON.parse(new TextDecoder().decode(init?.body as ArrayBuffer))).toEqual({ native_intake: binding });
  });

  it("does not follow or relay backend redirects", async () => {
    vi.mocked(fetch).mockResolvedValueOnce(new Response(null, {
      status: 302, headers: { location: "https://other.example.test", "X-Internal-Key": "upstream-secret" },
    }));
    const response = await POST(handoff(), context("delivery-handoff"));
    expect(response.status).toBe(302);
    expect(response.headers.has("location")).toBe(false);
    expect(response.headers.has("X-Internal-Key")).toBe(false);
    expect(vi.mocked(fetch).mock.calls[0][1]?.redirect).toBe("manual");
    expect(fetch).toHaveBeenCalledOnce();
  });
});
