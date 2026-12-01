import { NextResponse, type NextRequest } from "next/server";

import { controlPlaneApiBase, forwardOperatorRequest, operatorProxyHeaders } from "../../../_proxy";

export const runtime = "nodejs";

const requirementId = /^[a-zA-Z0-9_-]{1,32}$/;
const scopeId = /^[a-zA-Z0-9_-]{1,48}$/;
const digest = /^[a-f0-9]{64}$/;
const reviewFields = ["control_plane_run_id", "goal_id", "work_item_id"];

type RouteContext = { params: Promise<{ id: string; action: string }> };

async function proxyDelivery(request: NextRequest, context: RouteContext): Promise<Response> {
  const { id, action } = await context.params;
  const review = request.method === "GET" && action === "delivery-review";
  const confirm = request.method === "PUT" && action === "delivery-confirm";
  const handoff = request.method === "POST" && action === "delivery-handoff";
  if (!requirementId.test(id) || (!review && !confirm && !handoff)) {
    return NextResponse.json({ detail: "operator_route_not_found" }, { status: 404 });
  }

  const headers = await operatorProxyHeaders(request);
  if (headers instanceof Response) return headers;

  const target = new URL(`${controlPlaneApiBase().replace(/\/$/, "")}/requirements/${id}/${action}`);
  const query = request.nextUrl.searchParams;
  if (review) {
    if (
      query.size !== reviewFields.length ||
      reviewFields.some((field) => query.getAll(field).length !== 1 || !scopeId.test(query.get(field) ?? ""))
    ) {
      return NextResponse.json({ detail: "native_intake_scope_required" }, { status: 422 });
    }
    target.search = query.toString();
  } else {
    const body = await request.clone().json().catch(() => undefined);
    const binding = body?.native_intake;
    if (
      query.size ||
      typeof binding?.control_plane_run_id !== "string" ||
      !scopeId.test(binding.control_plane_run_id) ||
      typeof binding.native_request_hash !== "string" ||
      !digest.test(binding.native_request_hash)
    ) {
      return NextResponse.json({ detail: "native_intake_scope_required" }, { status: 422 });
    }
    if (handoff) headers.set("Idempotency-Key", `requirement-delivery:${id}`);
  }

  return forwardOperatorRequest(request, target, headers, "requirement_delivery_unavailable");
}

export const GET = proxyDelivery;
export const POST = proxyDelivery;
export const PUT = proxyDelivery;
