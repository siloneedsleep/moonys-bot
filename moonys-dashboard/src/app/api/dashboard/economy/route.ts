import { NextRequest, NextResponse } from "next/server";
import { z } from "zod";
import { existingGuild, recordId, type RecordDocument } from "../../../../lib/config-store";
import { adjustAmount, asInteger, MAX_ADJUSTMENT } from "../../../../lib/economy";
import { checkOrigin, isResponse, limitedJson, requireSession } from "../../../../lib/http";
import { mongoClient, moonysDb } from "../../../../lib/mongodb";
import { jsonSafe, snowflakeToLong } from "../../../../lib/snowflake";

const editSchema = z.object({ guild: z.string(), userId: z.string(), field: z.enum(["wallet", "bank"]), action: z.enum(["set", "add", "remove"]), amount: z.number().int().min(0).max(MAX_ADJUSTMENT), reason: z.string().trim().min(3).max(200) }).strict();

export async function GET(request: NextRequest) {
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    const guild = request.nextUrl.searchParams.get("guild") || "";
    const type = request.nextUrl.searchParams.get("type") || "wallet";
    if (!["wallet", "couple"].includes(type)) return NextResponse.json({ error: "Danh mục không hợp lệ." }, { status: 400 });
    const guildId = snowflakeToLong(guild);
    if (!await existingGuild(guild)) return NextResponse.json({ error: "Server không tồn tại." }, { status: 404 });
    const search = (request.nextUrl.searchParams.get("search") || "").trim();
    const userId = search && type === "wallet" ? snowflakeToLong(search) : null;
    const raw = Number(request.nextUrl.searchParams.get("page") || 1);
    const page = Number.isSafeInteger(raw) ? Math.max(1, Math.min(raw, 10000)) : 1;
    const query = { guild: guildId, bucket: type, ...(userId ? { key: userId } : {}) };
    const collection = (await moonysDb()).collection<RecordDocument>("records");
    const [rows, total] = await Promise.all([collection.find(query).sort({ score: -1, key: 1 }).skip((page - 1) * 20).limit(20).toArray(), collection.countDocuments(query)]);
    const levelIds = rows.map(row => recordId("user_level_data", guild, String(jsonSafe(row.key))));
    const levels = type === "wallet" && levelIds.length ? await collection.find({ _id: { $in: levelIds } }).toArray() : [];
    const byId = new Map(levels.map(row => [String(jsonSafe(row.key)), row.body]));
    return NextResponse.json(jsonSafe({ rows: rows.map(row => ({ ...row.body, id: row.key, levelData: byId.get(String(jsonSafe(row.key))) || null })), total, page }));
  } catch { return NextResponse.json({ error: "Không thể tải dữ liệu thành viên." }, { status: 503 }); }
}

export async function PATCH(request: NextRequest) {
  if (!checkOrigin(request)) return NextResponse.json({ error: "Yêu cầu không hợp lệ." }, { status: 403 });
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    const parsed = editSchema.safeParse(await limitedJson(request));
    if (!parsed.success) return NextResponse.json({ error: "Thông tin điều chỉnh không hợp lệ." }, { status: 400 });
    const { guild, userId, field, action, amount, reason } = parsed.data;
    const guildId = snowflakeToLong(guild), memberId = snowflakeToLong(userId);
    if (!await existingGuild(guild)) return NextResponse.json({ error: "Server không tồn tại." }, { status: 404 });
    const db = await moonysDb(), client = await mongoClient();
    const records = db.collection<RecordDocument>("records");
    const session = client.startSession();
    try {
      await session.withTransaction(async () => {
        const key = recordId("wallet", guild, userId);
        const current = await records.findOne({ _id: key }, { session });
        const wallet = asInteger(current?.body?.balance ?? current?.body?.wallet);
        const bank = asInteger(current?.body?.bank);
        const before = field === "wallet" ? wallet : bank;
        const after = adjustAmount(before, action, amount);
        const newWallet = field === "wallet" ? after : wallet;
        const newBank = field === "bank" ? after : bank;
        await records.updateOne({ _id: key }, {
          $set: { "body.balance": newWallet, "body.wallet": newWallet, "body.bank": newBank, score: newWallet },
          $setOnInsert: { guild: guildId, key: memberId, bucket: "wallet", "body.guild_id": guildId, "body.id": memberId },
        }, { upsert: true, session });
        await db.collection("dashboard_audit_logs").insertOne({ actor: user.username, action: `economy.${action}`, guild_id: guildId, target: userId, field, before, after, reason, created_at: new Date() }, { session });
      });
    } finally { await session.endSession(); }
    return NextResponse.json({ ok: true });
  } catch { return NextResponse.json({ error: "Không thể cập nhật số điểm. Hãy kiểm tra dữ liệu và thử lại." }, { status: 503 }); }
}
