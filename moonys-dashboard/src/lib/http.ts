import { NextRequest, NextResponse } from "next/server";
import { currentUser } from "./dashboard-auth";
import type { Session } from "./auth";

export function checkOrigin(request: NextRequest): boolean {
  const origin = request.headers.get("origin");
  const publicOrigin = process.env.DASHBOARD_PUBLIC_ORIGIN;
  const host = request.headers.get("host");
  const directOrigin = host ? `${request.nextUrl.protocol}//${host}` : "";
  return !!origin && (origin === request.nextUrl.origin || origin === directOrigin || (!!publicOrigin && origin === publicOrigin));
}

export async function requireSession(): Promise<Session | NextResponse> {
  const user = await currentUser();
  return user || NextResponse.json({ error: "Vui lòng đăng nhập." }, { status: 401 });
}

export function isResponse(value: Session | NextResponse): value is NextResponse {
  return value instanceof NextResponse;
}

export async function limitedJson(request: NextRequest): Promise<unknown> {
  const raw = await request.text();
  if (Buffer.byteLength(raw, "utf8") > 65536) throw new Error("Dữ liệu gửi lên quá lớn.");
  return JSON.parse(raw);
}

export function failure(error: unknown, status = 400): NextResponse {
  const message = error instanceof Error ? error.message : "Dữ liệu không hợp lệ.";
  return NextResponse.json({ error: message }, { status });
}
