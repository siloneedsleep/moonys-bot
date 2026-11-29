import { NextRequest, NextResponse } from "next/server";
import { existingGuild, type RecordDocument } from "../../../../lib/config-store";
import { isResponse, requireSession } from "../../../../lib/http";
import { moonysDb } from "../../../../lib/mongodb";
import { jsonSafe, snowflakeToLong } from "../../../../lib/snowflake";

const allowed = { tickets: "ticket_record", confessions: "confession_entry", giveaways: "giveaway", panels: "pick_role_panel" } as const;

export async function GET(request: NextRequest) {
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    const guild = request.nextUrl.searchParams.get("guild") || "";
    const category = request.nextUrl.searchParams.get("category") || "";
    const status = request.nextUrl.searchParams.get("status") || "";
    if (!Object.hasOwn(allowed, category)) return NextResponse.json({ error: "Danh mục không hợp lệ." }, { status: 400 });
    const bucket = allowed[category as keyof typeof allowed];
    const id = snowflakeToLong(guild);
    if (!await existingGuild(guild)) return NextResponse.json({ error: "Server không tồn tại." }, { status: 404 });
    const allowedStatus = category === "confessions" ? ["pending", "approved", "rejected", "deleted"] : category === "tickets" ? ["open", "closed", "deleted"] : category === "giveaways" ? ["active", "ended", "cancelled"] : [];
    if (status && !allowedStatus.includes(status)) return NextResponse.json({ error: "Trạng thái không hợp lệ." }, { status: 400 });
    const pageRaw = Number(request.nextUrl.searchParams.get("page") || 1);
    const page = Number.isSafeInteger(pageRaw) ? Math.max(1, Math.min(pageRaw, 10000)) : 1;
    const query = { guild: id, bucket, ...(status ? { "body.status": status } : {}) };
    const records = (await moonysDb()).collection<RecordDocument>("records");
    const projection = category === "confessions"
      ? { "body.author_id": 0, "body.reviewer_id": 0, "body.image_url": 0 }
      : undefined;
    const [rows, total] = await Promise.all([
      records.find(query, { projection }).sort({ "body.created_at": -1, key: -1 }).skip((page - 1) * 20).limit(20).toArray(),
      records.countDocuments(query),
    ]);
    const keys = category === "confessions" ? rows.map(row => `confession/${guild}/${BigInt(String(jsonSafe(row.key))).toString(16).padStart(10, "0")}`) : category === "panels" ? rows.map(row => `pickrole/${guild}/${String(jsonSafe(row.key))}`) : [];
    const jobs = keys.length ? await (await moonysDb()).collection<{ _id: string; status: string; result?: string }>("dashboard_jobs").find({ _id: { $in: keys } }).project({ _id: 1, status: 1, result: 1 }).toArray() : [];
    const config = category === "giveaways" ? await records.findOne({ _id: `config/${guild}/0` }) : null;
    return NextResponse.json(jsonSafe({ rows: rows.map(row => row.body), jobs, total, page, presets: config?.body?.giveaway_presets || {} }));
  } catch { return NextResponse.json({ error: "Không thể tải dữ liệu cộng đồng." }, { status: 503 }); }
}
