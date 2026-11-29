import { NextRequest, NextResponse } from "next/server";
import { logout } from "../../../../lib/dashboard-auth";
import { checkOrigin } from "../../../../lib/http";

export async function POST(request: NextRequest) {
  if (!checkOrigin(request)) return NextResponse.json({ error: "Yêu cầu không hợp lệ." }, { status: 403 });
  await logout();
  return NextResponse.json({ ok: true });
}
