import { randomBytes, randomUUID } from "node:crypto";
import { NextRequest, NextResponse } from "next/server";
import { type Long } from "mongodb";
import { z } from "zod";
import { ruleSchema } from "../../../../lib/autoresponder";
import { existingGuild, recordId, type RecordDocument } from "../../../../lib/config-store";
import { checkOrigin, isResponse, limitedJson, requireSession } from "../../../../lib/http";
import { mongoClient, moonysDb } from "../../../../lib/mongodb";
import { jsonSafe, snowflakeToLong } from "../../../../lib/snowflake";

const requestSchema = z.discriminatedUnion("action", [
  z.object({ guild: z.string(), action: z.literal("create"), rule: ruleSchema }).strict(),
  z.object({ guild: z.string(), action: z.literal("update"), ruleId: z.string().regex(/^[a-f0-9]{6,8}$/), rule: ruleSchema }).strict(),
  z.object({ guild: z.string(), action: z.literal("toggle"), ruleId: z.string().regex(/^[a-f0-9]{6,8}$/), enabled: z.boolean() }).strict(),
  z.object({ guild: z.string(), action: z.literal("delete"), ruleId: z.string().regex(/^[a-f0-9]{6,8}$/) }).strict(),
]);

export async function GET(request: NextRequest) {
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    const guild = request.nextUrl.searchParams.get("guild") || "";
    snowflakeToLong(guild);
    if (!await existingGuild(guild)) return NextResponse.json({ error: "Server không tồn tại." }, { status: 404 });
    const row = await (await moonysDb()).collection<RecordDocument>("records").findOne({ _id: recordId("autoresponder", guild) });
    return NextResponse.json(jsonSafe({ rules: Array.isArray(row?.body?.rules) ? row.body.rules : [] }));
  } catch { return NextResponse.json({ error: "Không thể tải quy tắc." }, { status: 503 }); }
}

export async function POST(request: NextRequest) {
  if (!checkOrigin(request)) return NextResponse.json({ error: "Yêu cầu không hợp lệ." }, { status: 403 });
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    const parsed = requestSchema.safeParse(await limitedJson(request));
    if (!parsed.success) return NextResponse.json({ error: parsed.error.issues[0]?.message || "Quy tắc không hợp lệ." }, { status: 400 });
    const data = parsed.data;
    const guildId = snowflakeToLong(data.guild);
    if (!await existingGuild(data.guild)) return NextResponse.json({ error: "Server không tồn tại." }, { status: 404 });
    const db = await moonysDb(), client = await mongoClient();
    const records = db.collection<RecordDocument>("records");
    const session = client.startSession();
    const generatedId = randomBytes(4).toString("hex");
    try {
      await session.withTransaction(async () => {
        const key = recordId("autoresponder", data.guild);
        const record = await records.findOne({ _id: key }, { session });
        const rules: Record<string, unknown>[] = Array.isArray(record?.body?.rules) ? record.body.rules : [];
        if (data.action === "create") {
          if (rules.length >= 50 || rules.some(rule => rule.rule_id === generatedId)) throw new Error("Không thể tạo thêm quy tắc.");
          rules.push({ rule_id: generatedId, guild_id: guildId, ...data.rule, embed_title: null, embed_color: "#C8B6FF", embed_image_url: null, allowed_channel_ids: [] });
        } else {
          const index = rules.findIndex(rule => rule.rule_id === data.ruleId);
          if (index < 0) throw new Error("Không tìm thấy quy tắc.");
          if (data.action === "delete") rules.splice(index, 1);
          else if (data.action === "toggle") rules[index] = { ...rules[index], enabled: data.enabled };
          else rules[index] = { ...rules[index], ...data.rule };
        }
        await records.updateOne({ _id: key }, { $set: { "body.rules": rules }, $setOnInsert: { guild: guildId, key: 0, bucket: "autoresponder", score: 0, "body.guild_id": guildId, "body.id": 0 } }, { session, upsert: true });
        await db.collection("dashboard_audit_logs").insertOne({ actor: user.username, action: `autoresponder.${data.action}`, guild_id: guildId, target: data.action === "create" ? generatedId : data.ruleId, created_at: new Date() }, { session });
        await db.collection<{ _id: string; guild_id: Long; bucket: string; revision: string }>("dashboard_change_revisions").updateOne({ _id: `autoresponder/${data.guild}` }, { $set: { guild_id: guildId, bucket: "autoresponder", revision: randomUUID() } }, { session, upsert: true });
      });
    } finally { await session.endSession(); }
    return NextResponse.json({ ok: true });
  } catch { return NextResponse.json({ error: "Không thể lưu quy tắc. Hãy kiểm tra kết nối và dữ liệu." }, { status: 503 }); }
}
