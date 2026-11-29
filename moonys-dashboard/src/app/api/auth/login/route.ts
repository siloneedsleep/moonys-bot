import { NextRequest, NextResponse } from "next/server";
import { z } from "zod";
import { login } from "../../../../lib/dashboard-auth";
import { checkOrigin, limitedJson } from "../../../../lib/http";

const schema = z.object({ username: z.string().min(1).max(64), password: z.string().min(1).max(1024) });

export async function POST(request: NextRequest) {
  if (!checkOrigin(request)) return NextResponse.json({ error: "Yêu cầu không hợp lệ." }, { status: 403 });
  try {
    const data = schema.safeParse(await limitedJson(request));
    if (!data.success) return NextResponse.json({ error: "Thông tin không hợp lệ." }, { status: 400 });
    const identity = request.headers.get("x-vercel-forwarded-for")?.split(",")[0]?.trim() || "unknown";
    const result = await login(data.data.username, data.data.password, identity);
    if (result === "limited") return NextResponse.json({ error: "Quá nhiều lần thử. Vui lòng chờ 15 phút." }, { status: 429 });
    if (result === "invalid") return NextResponse.json({ error: "Tên đăng nhập hoặc mật khẩu không đúng." }, { status: 401 });
    return NextResponse.json({ ok: true });
  } catch { return NextResponse.json({ error: "Không thể đăng nhập. Kiểm tra cấu hình hệ thống." }, { status: 503 }); }
}
