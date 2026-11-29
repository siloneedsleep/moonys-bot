import { NextRequest, NextResponse } from "next/server";
import type { Document } from "mongodb";
import { z } from "zod";
import { existingGuild, recordId, type RecordDocument } from "../../../../lib/config-store";
import { checkOrigin, isResponse, limitedJson, requireSession } from "../../../../lib/http";
import { mongoClient, moonysDb } from "../../../../lib/mongodb";
import { snowflakeToLong } from "../../../../lib/snowflake";

const common = { guild: z.string(), panelId: z.string().regex(/^[1-9]\d{0,15}$/) };
const schema = z.discriminatedUnion("action", [
  z.object({ ...common, action: z.literal("delete") }).strict(),
  z.object({ ...common, action: z.literal("update"), uiStyle: z.enum(["buttons", "select"]), selectionMode: z.enum(["unique", "multiple"]) }).strict(),
]);

export async function POST(request: NextRequest) {
  if (!checkOrigin(request)) return NextResponse.json({ error: "Yêu cầu không hợp lệ." }, { status: 403 });
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    if (user.role !== "owner") return NextResponse.json({ error: "Chỉ owner được quản lý bảng vai trò." }, { status: 403 });
    const parsed = schema.safeParse(await limitedJson(request));
    if (!parsed.success) return NextResponse.json({ error: "Yêu cầu không hợp lệ." }, { status: 400 });
    const data = parsed.data, guildId = snowflakeToLong(data.guild), panelId = Number(data.panelId);
    if (!Number.isSafeInteger(panelId) || !await existingGuild(data.guild)) return NextResponse.json({ error: "Server hoặc bảng không hợp lệ." }, { status: 404 });
    const db = await moonysDb(), session = (await mongoClient()).startSession();
    try {
      await session.withTransaction(async () => {
        const panel = await db.collection<RecordDocument>("records").findOne({ _id: recordId("pick_role_panel", data.guild, data.panelId) }, { session });
        if (!panel) throw new Error("Không tìm thấy bảng.");
        const key = `pickrole/${data.guild}/${data.panelId}`;
        const jobs = db.collection<{ _id: string; status: string } & Document>("dashboard_jobs");
        const old = await jobs.findOne({ _id: key }, { session });
        if (old && ["queued", "processing"].includes(old.status)) throw new Error("Bảng đang được xử lý.");
        await jobs.replaceOne({ _id: key }, { guild_id: guildId, panel_id: panelId, kind: "pickrole", action: data.action, status: "queued", actor: user.username, created_at: new Date(), ...(data.action === "update" ? { ui_style: data.uiStyle, selection_mode: data.selectionMode } : {}) }, { upsert: true, session });
        await db.collection("dashboard_audit_logs").insertOne({ actor: user.username, action: `pickrole.${data.action}`, guild_id: guildId, target: data.panelId, created_at: new Date() }, { session });
      });
    } finally { await session.endSession(); }
    return NextResponse.json({ ok: true, message: "Đã chuyển yêu cầu đến bot." }, { status: 202 });
  } catch { return NextResponse.json({ error: "Không thể gửi yêu cầu; bảng có thể đang được xử lý." }, { status: 409 }); }
}
