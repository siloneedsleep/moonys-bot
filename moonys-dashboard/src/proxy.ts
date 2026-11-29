import { NextRequest, NextResponse } from "next/server";
import { verifySession } from "./lib/auth";

const publicRoutes = new Set(["/login", "/api/auth/login", "/api/health"]);

export function proxy(request: NextRequest) {
  const pathname = request.nextUrl.pathname;
  const path = pathname === "/moonys" ? "/" : pathname.startsWith("/moonys/") ? pathname.slice(7) : pathname;
  if (publicRoutes.has(path)) return NextResponse.next();

  const token = request.cookies.get("moonys_session")?.value;
  const secret = process.env.DASHBOARD_SESSION_SECRET;
  try {
    if (token && secret && verifySession(token, secret)) return NextResponse.next();
  } catch {
    // Missing or invalid session configuration must never grant access.
  }
  if (path.startsWith("/api/")) return NextResponse.json({ error: "Vui lòng đăng nhập." }, { status: 401 });
  return NextResponse.redirect(new URL("/moonys/login", request.url));
}

export const config = { matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"] };
