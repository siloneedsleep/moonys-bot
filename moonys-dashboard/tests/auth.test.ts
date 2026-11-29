import assert from "node:assert/strict";
import { test } from "node:test";
import { hashPassword, signSession, verifyPassword, verifySession } from "../src/lib/auth";

test("passwords are salted and verified", async () => {
  const hash = await hashPassword("mot-mat-khau-rieng");
  assert.notEqual(hash, await hashPassword("mot-mat-khau-rieng"));
  assert.equal(await verifyPassword("mot-mat-khau-rieng", hash), true);
  assert.equal(await verifyPassword("khong-dung", hash), false);
  assert.equal(await verifyPassword("mot-mat-khau-rieng", "invalid"), false);
  await assert.rejects(hashPassword("moonys1234"));
});

test("sessions reject expiry, tampering and weak secrets", () => {
  const secret = "a".repeat(32);
  const data = { uid: "123", username: "Admin", role: "owner" as const, iat: 100, exp: 200 };
  const token = signSession(data, secret);
  assert.deepEqual(verifySession(token, secret, 150), data);
  assert.equal(verifySession(token, secret, 200), null);
  assert.equal(verifySession(token + "x", secret, 150), null);
  assert.throws(() => signSession(data, "weak"));
});
