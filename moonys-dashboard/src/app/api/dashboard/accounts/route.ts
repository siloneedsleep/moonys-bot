import { ObjectId } from "mongodb";
import { NextRequest, NextResponse } from "next/server";
import { z } from "zod";
import { hashPassword } from "../../../../lib/auth";
import { checkOrigin, isResponse, limitedJson, requireSession } from "../../../../lib/http";
import { mongoClient, moonysDb } from "../../../../lib/mongodb";

const username = z.string().regex(/^[A-Za-z0-9_.-]{3,32}$/);
const password = z.string().min(12).max(256);
const requestSchema = z.discriminatedUnion("action", [
  z.object({ action: z.literal("create"), username, password }).strict(),
  z.object({ action: z.literal("reset"), userId: z.string().regex(/^[a-f0-9]{24}$/), password }).strict(),
  z.object({ action: z.literal("delete"), userId: z.string().regex(/^[a-f0-9]{24}$/) }).strict(),
]);

export async function GET() {
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    if (user.role !== "owner") return NextResponse.json({ error: "Chỉ owner được quản lý tài khoản." }, { status: 403 });
    const rows = await (await moonysDb()).collection("dashboard_users").find({}, { projection: { username: 1, role: 1, created_at: 1, last_login_at: 1 } }).sort({ username: 1 }).limit(100).toArray();
    return NextResponse.json({ accounts: rows.map(row => ({ id: row._id.toString(), username: row.username, role: row.role, created_at: row.created_at, last_login_at: row.last_login_at })) });
  } catch { return NextResponse.json({ error: "Không thể tải tài khoản." }, { status: 503 }); }
}

export async function POST(request: NextRequest) {
  if (!checkOrigin(request)) return NextResponse.json({ error: "Yêu cầu không hợp lệ." }, { status: 403 });
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    if (user.role !== "owner") return NextResponse.json({ error: "Chỉ owner được quản lý tài khoản." }, { status: 403 });
    const parsed = requestSchema.safeParse(await limitedJson(request));
    if (!parsed.success) return NextResponse.json({ error: "Tên tài khoản hoặc mật khẩu không hợp lệ." }, { status: 400 });
    const data = parsed.data;
    if (data.action !== "create" && data.userId === user.uid) return NextResponse.json({ error: "Không thể thao tác tài khoản đang dùng tại đây." }, { status: 400 });
    const newHash = data.action !== "delete" ? await hashPassword(data.password) : "";
    const db = await moonysDb(), client = await mongoClient();
    const users = db.collection("dashboard_users");
    await users.createIndex({ username: 1 }, { unique: true });
    const session = client.startSession();
    try {
      await session.withTransaction(async () => {
        let target: string;
        if (data.action === "create") {
          await users.insertOne({ username: data.username, password_hash: newHash, role: "staff", created_at: new Date(), updated_at: new Date(), session_version: "" }, { session });
          target = data.username;
        } else {
          const id = new ObjectId(data.userId);
          const account = await users.findOne({ _id: id }, { session });
          if (!account) throw new Error("Không tìm thấy tài khoản.");
          target = String(account.username);
          if (data.action === "delete") {
            if (account.role === "owner") {
              await db.collection<{ _id: string; revision: number }>("dashboard_meta").updateOne({ _id: "owners" }, { $inc: { revision: 1 } }, { session, upsert: true });
              if (await users.countDocuments({ role: "owner" }, { session }) <= 1) throw new Error("Không thể xóa owner cuối cùng.");
            }
            await users.deleteOne({ _id: id }, { session });
          } else {
            await users.updateOne({ _id: id }, { $set: { password_hash: newHash, session_version: "", updated_at: new Date() } }, { session });
          }
        }
        await db.collection("dashboard_audit_logs").insertOne({ actor: user.username, action: `account.${data.action}`, guild_id: null, target, created_at: new Date() }, { session });
      });
    } finally { await session.endSession(); }
    return NextResponse.json({ ok: true });
  } catch { return NextResponse.json({ error: "Không thể cập nhật tài khoản. Tên có thể đã tồn tại hoặc không thể xóa owner cuối cùng." }, { status: 409 }); }
}
