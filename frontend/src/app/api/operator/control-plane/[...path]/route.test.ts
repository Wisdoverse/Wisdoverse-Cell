import { beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

const authMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/auth/config", () => ({ auth: authMock }));

import { DELETE, GET, PATCH, POST, PUT } from "./route";

const context = { params: Promise.resolve({ path: ["executions", "run-1", "control"] }) };

describe("operator control plane proxy", () => {
  beforeEach(() => {
    vi.stubEnv("CONTROL_PLANE_OPERATOR_TOKEN", "server-secret");
    vi.stubEnv("CONTROL_PLANE_INTERNAL_KEY", "internal-secret");
    vi.stubEnv("PM_API_KEY", "server-api-key");
    vi.stubEnv("CONTROL_PLANE_API_BASE_URL", "http://control-plane.test/api/v1");
    vi.stubEnv("AUTH_URL", undefined);
    vi.stubEnv("NEXTAUTH_URL", undefined);
    authMock.mockReset();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ state: "requested" }), {
      status: 200,
      headers: {
        "X-Control-Plane-Operator-Token": "upstream-secret",
        "X-Internal-Key": "upstream-internal-secret",
        "X-API-Key": "upstream-api-key",
      },
    })));
  });

  it("forwards authenticated operations using server-held credentials", async () => {
    authMock.mockResolvedValue({ user: { role: "admin" } });
    const request = new NextRequest("http://localhost/api/operator/control-plane/executions/run-1/control", {
      method: "POST",
      headers: {
        "content-type": "application/json",
        origin: "http://localhost",
        "X-Control-Plane-Operator-Token": "attacker-value",
        "X-Internal-Key": "untrusted-internal-key",
        "X-API-Key": "untrusted-api-key",
      },
      body: JSON.stringify({ company_id: "co-1", action: "pause", reason: "review" }),
    });
    const response = await POST(request, context);
    expect(response.status).toBe(200);
    expect(String(vi.mocked(fetch).mock.calls[0][0])).toBe("http://control-plane.test/api/v1/control-plane/executions/run-1/control");
    const init = vi.mocked(fetch).mock.calls[0][1] as RequestInit;
    expect(new Headers(init.headers).get("X-Control-Plane-Operator-Token")).toBe("server-secret");
    expect(new Headers(init.headers).get("X-Control-Plane-Operator-Token")).not.toBe("attacker-value");
    expect(new Headers(init.headers).get("X-Internal-Key")).toBe("internal-secret");
    expect(response.headers.get("X-Control-Plane-Operator-Token")).toBeNull();
    expect(new Headers(init.headers).get("X-API-Key")).toBe("server-api-key");
    expect(response.headers.get("X-Internal-Key")).toBeNull();
    expect(response.headers.get("X-API-Key")).toBeNull();
  });

  it("omits the API key when no server key is configured", async () => {
    authMock.mockResolvedValue({ user: { role: "admin" } });
    vi.stubEnv("PM_API_KEY", "");
    const request = new NextRequest("http://localhost/api/operator/control-plane/executions", {
      headers: { "X-API-Key": "untrusted-api-key" },
    });
    expect((await GET(request, context)).status).toBe(200);
    const init = vi.mocked(fetch).mock.calls[0][1] as RequestInit;
    expect(new Headers(init.headers).get("X-API-Key")).toBeNull();
  });

  it("denies reads and writes to non-admin users before contacting the backend", async () => {
    authMock.mockResolvedValue({ user: { role: "viewer" } });
    const request = new NextRequest("http://localhost/api/operator/control-plane/executions", {
      method: "POST", headers: { "content-type": "application/json", origin: "http://localhost" }, body: "{}",
    });
    const response = await POST(request, context);
    expect(response.status).toBe(403);
    const readResponse = await GET(new NextRequest("http://localhost/api/operator/control-plane/executions"), context);
    expect(readResponse.status).toBe(403);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("requires both server-side credentials", async () => {
    authMock.mockResolvedValue({ user: { role: "admin" } });
    vi.stubEnv("CONTROL_PLANE_INTERNAL_KEY", "");
    vi.stubEnv("INTERNAL_SERVICE_KEY", "");
    const request = new NextRequest("http://localhost/api/operator/control-plane/executions");
    const response = await GET(request, context);
    expect(response.status).toBe(503);
    expect(fetch).not.toHaveBeenCalled();

    vi.stubEnv("CONTROL_PLANE_INTERNAL_KEY", "internal-secret");
    vi.stubEnv("CONTROL_PLANE_OPERATOR_TOKEN", "");
    const missingOperator = await GET(request, context);
    expect(missingOperator.status).toBe(503);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("uses the documented internal service key fallback", async () => {
    authMock.mockResolvedValue({ user: { role: "admin" } });
    vi.stubEnv("CONTROL_PLANE_INTERNAL_KEY", "");
    vi.stubEnv("INTERNAL_SERVICE_KEY", "fallback-secret");
    await GET(new NextRequest("http://localhost/api/operator/control-plane/executions"), context);
    const init = vi.mocked(fetch).mock.calls[0][1] as RequestInit;
    expect(new Headers(init.headers).get("X-Internal-Key")).toBe("fallback-secret");
  });

  describe.each([
    { method: "POST", handle: POST },
    { method: "PUT", handle: PUT },
    { method: "PATCH", handle: PATCH },
    { method: "DELETE", handle: DELETE },
  ])("$method origin policy", ({ method, handle }) => {
    const publicOrigin = "https://board.example.test:8443";
    const alternateOrigin = "https://other.example.test";
    const internalOrigin = "http://web:3000";

    it.each([
      ["matches AUTH_URL", publicOrigin, alternateOrigin, publicOrigin, 200],
      ["matches NEXTAUTH_URL when AUTH_URL is unset", undefined, publicOrigin, publicOrigin, 200],
      ["matches the request origin when both settings are unset", undefined, undefined, internalOrigin, 200],
      ["matches the lower priority origin", publicOrigin, alternateOrigin, alternateOrigin, 403],
      ["matches only the listener origin", publicOrigin, undefined, internalOrigin, 403],
      ["uses a different scheme", publicOrigin, undefined, "http://board.example.test:8443", 403],
      ["uses a different port", publicOrigin, undefined, "https://board.example.test", 403],
      ["omits Origin", publicOrigin, undefined, undefined, 403],
    ])("%s", async (_, authUrl, nextAuthUrl, origin, status) => {
      authMock.mockResolvedValue({ user: { role: "admin" } });
      vi.stubEnv("AUTH_URL", authUrl);
      vi.stubEnv("NEXTAUTH_URL", nextAuthUrl);
      const request = new NextRequest(`${internalOrigin}/api/operator/control-plane/executions/run-1/control`, {
        method,
        headers: origin ? {
          origin,
          "x-forwarded-host": new URL(origin).host,
          "x-forwarded-proto": new URL(origin).protocol.slice(0, -1),
        } : {},
        body: "{}",
      });

      expect((await handle(request, context)).status).toBe(status);
      if (status === 403) {
        expect(fetch).not.toHaveBeenCalled();
      } else {
        expect(fetch).toHaveBeenCalledOnce();
        const [target, init] = vi.mocked(fetch).mock.calls[0];
        expect(String(target)).toBe("http://control-plane.test/api/v1/control-plane/executions/run-1/control");
        expect(init?.method).toBe(method);
        expect(new Headers(init?.headers).get("X-API-Key")).toBe("server-api-key");
      }
    });
  });

  it.each(["invalid-url", "file:///board", "https://user:secret@board.example.test"])(
    "rejects an invalid public URL %s without forwarding",
    async (publicUrl) => {
      authMock.mockResolvedValue({ user: { role: "admin" } });
      vi.stubEnv("NEXTAUTH_URL", publicUrl);
      const request = new NextRequest("http://web:3000/api/operator/control-plane/executions", {
        method: "POST",
        headers: { origin: URL.parse(publicUrl)?.origin ?? "http://web:3000" },
        body: "{}",
      });
      expect((await POST(request, context)).status).toBe(403);
      expect(fetch).not.toHaveBeenCalled();
    },
  );

  it("preserves backend company-scope denials for requests outside the operator grant", async () => {
    authMock.mockResolvedValue({ user: { role: "admin" } });
    vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify({ detail: "operator_scope_denied" }), { status: 403 }));
    const request = new NextRequest("http://localhost/api/operator/control-plane/executions/run-1/control", {
      method: "POST", headers: { "content-type": "application/json", origin: "http://localhost" },
      body: JSON.stringify({ company_id: "out-of-scope", action: "pause", reason: "review" }),
    });
    const response = await POST(request, context);
    expect(response.status).toBe(403);
    expect(await response.json()).toEqual({ detail: "operator_scope_denied" });
  });
});
