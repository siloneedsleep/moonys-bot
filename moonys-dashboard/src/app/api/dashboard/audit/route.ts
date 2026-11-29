import { NextRequest, NextResponse } from "next/server";
import { existingGuild } from "../../../../lib/config-store";
import { isResponse, requireSession } from "../../../../lib/http";
import { moonysDb } from "../../../../lib/mongodb";
import { jsonSafe, snowflakeToLong } from "../../../../lib/snowflake";

export async function GET(request: NextRequest) {
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    const guild = request.nextUrl.searchParams.get("guild") || "";
    const guildId = snowflakeToLong(guild);
    if (!await existingGuild(guild)) return NextResponse.json({ error: "Server không tồn tại." }, { status: 404 });
    const raw = Number(request.nextUrl.searchParams.get("page") || 1);
    const page = Number.isSafeInteger(raw) ? Math.max(1, Math.min(raw, 10000)) : 1;
    const collection = (await moonysDb()).collection("dashboard_audit_logs");
    const query = { $or: [{ guild_id: guildId }, { guild_id: null }] };
    const [rows, total] = await Promise.all([collection.find(query).sort({ created_at: -1 }).skip((page - 1) * 20).limit(20).toArray(), collection.countDocuments(query)]);
    return NextResponse.json(jsonSafe({ rows, total, page }));
  } catch { return NextResponse.json({ error: "Không thể tải nhật ký." }, { status: 503 }); }
}
