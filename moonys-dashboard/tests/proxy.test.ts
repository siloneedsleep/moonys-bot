import assert from "node:assert/strict";
import { test } from "node:test";
import { NextRequest } from "next/server";
import { proxy } from "../src/proxy";
import { signSession } from "../src/lib/auth";

test("proxy protects pages and APIs while allowing login and health", () => {
  const secret = "a".repeat(32);
  process.env.DASHBOARD_SESSION_SECRET = secret;
  const request = (path: string, cookie = "") => new NextRequest(`http://localhost:3000/moonys${path}`, { headers: cookie ? { cookie } : {} });
  assert.equal(proxy(request("/login")).status, 200);
  assert.equal(proxy(request("/api/health")).status, 200);
  assert.equal(proxy(request("/api/dashboard/guilds")).status, 401);
  assert.equal(proxy(request("/security")).status, 307);
  assert.match(proxy(request("/security")).headers.get("location") || "", /\/moonys\/login$/);
  const now = Math.floor(Date.now() / 1000);
  const token = signSession({ uid: "abc", username: "Admin", role: "owner", iat: now, exp: now + 60 }, secret);
  assert.equal(proxy(request("/api/dashboard/guilds", `moonys_session=${token}`)).status, 200);
  assert.equal(proxy(request("/api/dashboard/guilds", `moonys_session=${token}x`)).status, 401);
});
