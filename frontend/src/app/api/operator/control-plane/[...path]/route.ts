import type { NextRequest } from "next/server";

import { controlPlaneApiBase, forwardOperatorRequest, operatorProxyHeaders } from "../../_proxy";

export const runtime = "nodejs";

type RouteContext = { params: Promise<{ path: string[] }> };

async function proxyControlPlane(request: NextRequest, context: RouteContext): Promise<Response> {
  const headers = await operatorProxyHeaders(request);
  if (headers instanceof Response) return headers;

  const { path } = await context.params;
  const safePath = path.map((segment) => encodeURIComponent(segment)).join("/");
  const target = new URL(`${controlPlaneApiBase().replace(/\/$/, "")}/control-plane/${safePath}`);
  target.search = request.nextUrl.search;

  return forwardOperatorRequest(
    request, target, headers, "control_plane_unavailable", path.includes("run") ? 120_000 : 30_000,
  );
}

export const GET = proxyControlPlane;
export const POST = proxyControlPlane;
export const PUT = proxyControlPlane;
export const PATCH = proxyControlPlane;
export const DELETE = proxyControlPlane;
