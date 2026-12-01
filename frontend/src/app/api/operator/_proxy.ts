import { NextResponse, type NextRequest } from "next/server";

import { auth } from "@/lib/auth/config";

export async function operatorProxyHeaders(request: NextRequest): Promise<Headers | Response> {
  const session = await auth();
  if (!session?.user) return NextResponse.json({ detail: "authentication_required" }, { status: 401 });

  // The deployment operator token is not tenant-scoped, so only board admins
  // may use this proxy for reads or mutations.
  if (session.user.role !== "admin") {
    return NextResponse.json({ detail: "admin_role_required" }, { status: 403 });
  }
  if (request.method !== "GET") {
    // Next.js can use its internal listener address when it runs behind a proxy.
    const publicUrl = process.env.AUTH_URL ?? process.env.NEXTAUTH_URL;
    const expectedUrl = publicUrl ? URL.parse(publicUrl) : request.nextUrl;
    if (
      !expectedUrl ||
      !["http:", "https:"].includes(expectedUrl.protocol) ||
      expectedUrl.username ||
      expectedUrl.password ||
      request.headers.get("origin") !== expectedUrl.origin
    ) {
      return NextResponse.json({ detail: "cross_origin_request_denied" }, { status: 403 });
    }
  }

  const operatorToken = process.env.CONTROL_PLANE_OPERATOR_TOKEN?.trim();
  const internalKey = process.env.CONTROL_PLANE_INTERNAL_KEY?.trim() || process.env.INTERNAL_SERVICE_KEY?.trim();
  if (!operatorToken || !internalKey) {
    return NextResponse.json({ detail: "operator_proxy_not_configured" }, { status: 503 });
  }

  const headers = new Headers();
  headers.set("accept", request.headers.get("accept") ?? "application/json");
  headers.set("X-Control-Plane-Operator-Token", operatorToken);
  headers.set("X-Internal-Key", internalKey);
  const apiKey = process.env.PM_API_KEY?.trim();
  if (apiKey) headers.set("X-API-Key", apiKey);
  const contentType = request.headers.get("content-type");
  if (contentType) headers.set("content-type", contentType);

  return headers;
}

export function controlPlaneApiBase(): string {
  return process.env.CONTROL_PLANE_API_BASE_URL?.trim() ||
    (process.env.NODE_ENV === "development"
      ? "http://127.0.0.1:8000/api/v1"
      : "http://cell:8000/api/v1");
}

export async function forwardOperatorRequest(
  request: NextRequest,
  target: URL,
  headers: Headers,
  unavailable: string,
  timeout = 30_000,
): Promise<Response> {
  const hasBody = request.method !== "GET" && request.method !== "HEAD";
  let upstream: Response;
  try {
    upstream = await fetch(target, {
      method: request.method,
      headers,
      body: hasBody ? await request.arrayBuffer() : undefined,
      cache: "no-store",
      redirect: "manual",
      signal: AbortSignal.timeout(timeout),
    });
  } catch {
    return NextResponse.json({ detail: unavailable }, { status: 502 });
  }

  const responseHeaders = new Headers();
  for (const name of ["content-type", "cache-control", "etag"]) {
    const value = upstream.headers.get(name);
    if (value) responseHeaders.set(name, value);
  }
  return new Response(upstream.body ? await upstream.arrayBuffer() : null, {
    status: upstream.status,
    headers: responseHeaders,
  });
}
