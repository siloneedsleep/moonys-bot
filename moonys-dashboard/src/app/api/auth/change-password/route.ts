import { ObjectId } from "mongodb";
import { NextRequest, NextResponse } from "next/server";
import { z } from "zod";
import { hashPassword, verifyPassword } from "../../../../lib/auth";
import { currentUser, logout } from "../../../../lib/dashboard-auth";
import { mongoClient, moonysDb } from "../../../../lib/mongodb";
import { checkOrigin, limitedJson } from "../../../../lib/http";

const schema = z.object({ currentPassword: z.string().min(1).max(1024), newPassword: z.string().min(12).max(256) });

export async function POST(request: NextRequest) {
  if (!checkOrigin(request)) return NextResponse.json({ error: "Yêu cầu không hợp lệ." }, { status: 403 });
  try {
    const session = await currentUser();
    if (!session) return NextResponse.json({ error: "Chưa đăng nhập." }, { status: 401 });
    const body = schema.safeParse(await limitedJson(request));
    if (!body.success) return NextResponse.json({ error: "Mật khẩu mới phải có ít nhất 12 ký tự." }, { status: 400 });
    const db = await moonysDb();
    const users = db.collection("dashboard_users");
    const user = await users.findOne({ _id: new ObjectId(session.uid) });
    if (!user || typeof user.password_hash !== "string" || !await verifyPassword(body.data.currentPassword, user.password_hash)) return NextResponse.json({ error: "Mật khẩu hiện tại không đúng." }, { status: 401 });
    const password_hash = await hashPassword(body.data.newPassword);
    const transaction = (await mongoClient()).startSession();
    let updated = false;
    try {
      updated = await transaction.withTransaction(async () => {
        const result = await users.updateOne({ _id: user._id, password_hash: user.password_hash, session_version: session.sid }, { $set: { password_hash, updated_at: new Date(), session_version: "" } }, { session: transaction });
        if (!result.modifiedCount) return false;
        await db.collection("dashboard_audit_logs").insertOne({ actor: session.username, action: "auth.change_password", guild_id: null, target: session.username, created_at: new Date() }, { session: transaction });
        return true;
      });
    } finally { await transaction.endSession(); }
    if (!updated) return NextResponse.json({ error: "Tài khoản đã thay đổi. Hãy thử lại." }, { status: 409 });
    await logout();
    return NextResponse.json({ ok: true });
  } catch { return NextResponse.json({ error: "Không thể đổi mật khẩu." }, { status: 503 }); }
}
