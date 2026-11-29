import { NextRequest, NextResponse } from "next/server";
import { z } from "zod";
import { existingGuild, recordId, type RecordDocument } from "../../../../lib/config-store";
import { checkOrigin, isResponse, limitedJson, requireSession } from "../../../../lib/http";
import { mongoClient, moonysDb } from "../../../../lib/mongodb";
import { snowflakeToLong } from "../../../../lib/snowflake";

const schema = z.object({ guild: z.string(), confessionId: z.string().regex(/^[a-f0-9]{10}$/), action: z.enum(["approve", "reject"]), reason: z.string().trim().max(500).default("") }).strict();

export async function POST(request: NextRequest) {
  if (!checkOrigin(request)) return NextResponse.json({ error: "Yêu cầu không hợp lệ." }, { status: 403 });
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    const parsed = schema.safeParse(await limitedJson(request));
    if (!parsed.success) return NextResponse.json({ error: "Yêu cầu không hợp lệ." }, { status: 400 });
    const { guild, confessionId, action, reason } = parsed.data;
    const guildId = snowflakeToLong(guild);
    if (!await existingGuild(guild)) return NextResponse.json({ error: "Server không tồn tại." }, { status: 404 });
    const db = await moonysDb(), client = await mongoClient();
    const jobs = db.collection<{ _id: string; guild_id: typeof guildId; confession_id: string; action: string; reason: string; kind: string; status: string; actor: string; created_at: Date }>("dashboard_jobs");
    const session = client.startSession();
    try {
      await session.withTransaction(async () => {
        const entry = await db.collection<RecordDocument>("records").findOne({ _id: recordId("confession_entry", guild, BigInt(`0x${confessionId}`).toString()) }, { session });
        if (!entry || entry.body.status !== "pending" || entry.body.publishing) throw new Error("Bài không còn chờ duyệt.");
        const key = `confession/${guild}/${confessionId}`;
        const previous = await jobs.findOne({ _id: key }, { session });
        if (previous && ["queued", "processing"].includes(previous.status)) throw new Error("Bài đang được xử lý.");
        await jobs.replaceOne({ _id: key }, { guild_id: guildId, confession_id: confessionId, action, reason, kind: "confession", status: "queued", actor: user.username, created_at: new Date() }, { upsert: true, session });
        await db.collection("dashboard_audit_logs").insertOne({ actor: user.username, action: `confession.${action}`, guild_id: guildId, target: confessionId, created_at: new Date() }, { session });
      });
    } finally { await session.endSession(); }
    return NextResponse.json({ ok: true, message: "Đã chuyển yêu cầu đến bot để xử lý." }, { status: 202 });
  } catch { return NextResponse.json({ error: "Không thể gửi yêu cầu; bài có thể đã được xử lý." }, { status: 409 }); }
}
