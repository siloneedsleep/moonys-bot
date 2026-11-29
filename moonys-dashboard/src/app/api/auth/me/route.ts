import { NextResponse } from "next/server";
import { currentUser } from "../../../../lib/dashboard-auth";

export async function GET() {
  const user = await currentUser();
  return user ? NextResponse.json({ username: user.username, role: user.role }) : NextResponse.json({ error: "Chưa đăng nhập." }, { status: 401 });
}
