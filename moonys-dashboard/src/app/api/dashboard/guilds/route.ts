import { NextResponse } from "next/server";
import { isResponse, requireSession } from "../../../../lib/http";
import { moonysDb } from "../../../../lib/mongodb";
import { jsonSafe } from "../../../../lib/snowflake";

export async function GET() {
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    const rows = await (await moonysDb()).collection("records").find({ bucket: "config" }).project({ guild: 1 }).limit(100).toArray();
    return NextResponse.json({ guilds: rows.map(row => String(jsonSafe(row.guild))) });
  } catch { return NextResponse.json({ error: "Không thể tải danh sách server." }, { status: 503 }); }
}
