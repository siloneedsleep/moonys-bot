import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { Long } from "mongodb";
import config from "../next.config";
import { validateRegex } from "../src/lib/autoresponder";
import { parseConfigChanges } from "../src/lib/config-validation";
import { adjustAmount, asInteger } from "../src/lib/economy";

test("configuration accepts only allowed fields and preserves large Discord IDs", () => {
  const values = parseConfigChanges("security", { trap: "1516046884609720350", whitelisted_user_ids: "914831312295165982,1516046884609720350" });
  assert.ok(Long.isLong(values.trap));
  assert.equal(values.trap.toString(), "1516046884609720350");
  assert.deepEqual((values.whitelisted_user_ids as Long[]).map(id => id.toString()), ["914831312295165982", "1516046884609720350"]);
  assert.throws(() => parseConfigChanges("security", { "guild_id.$gt": "1" }));
  assert.throws(() => parseConfigChanges("security", { trap: 1516046884609720350 }));
  assert.throws(() => parseConfigChanges("security", { trap: "99999999999999999999" }));
  assert.throws(() => parseConfigChanges("security", { verify_mode: "unknown" }));
  assert.throws(() => parseConfigChanges("__proto__", { anything: true }));
});

test("regex safety rejects repeated and nested quantifiers", () => {
  for (const pattern of ["hello", "^moon[a-z]+$"]) assert.equal(validateRegex(pattern), true);
  for (const pattern of ["(a+)+$", "(a|aa)+$", "a+a+$", "(?=secret)", "(a)\\1", "[a-"]) assert.equal(validateRegex(pattern), false);
});

test("balance changes respect bounds and reject unsafe BSON values", () => {
  assert.equal(adjustAmount(100, "add", 25), 125);
  assert.equal(adjustAmount(100, "remove", 125), 0);
  assert.equal(adjustAmount(99_999_999_999, "add", 25), 100_000_000_000);
  assert.throws(() => adjustAmount(100, "set", -1));
  assert.throws(() => asInteger(Long.fromString("9007199254740992")));
});

test("deployment paths and JSON configuration are valid", () => {
  assert.equal(config.basePath, "/moonys");
  assert.equal(JSON.parse(readFileSync("vercel.json", "utf8")).framework, "nextjs");
  assert.equal(JSON.parse(readFileSync("vercel-root-rewrite.example.json", "utf8")).rewrites[0].source, "/moonys/:path*");
});
