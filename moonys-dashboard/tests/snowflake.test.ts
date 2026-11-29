import assert from "node:assert/strict";
import { test } from "node:test";
import { Long } from "mongodb";
import { jsonSafe, snowflakeToLong } from "../src/lib/snowflake";

test("Discord IDs roundtrip exactly through BSON and JSON", () => {
  for (const id of ["1516046884609720350", "914831312295165982"]) {
    const value = snowflakeToLong(id);
    assert.ok(Long.isLong(value));
    assert.equal(JSON.stringify(jsonSafe({ guild: value, nested: [value] })), JSON.stringify({ guild: id, nested: [id] }));
  }
});

test("rejects malformed, overflowed and already-rounded IDs", () => {
  for (const id of ["0", "abc", "99999999999999999999", "012345678901234567"]) {
    assert.throws(() => snowflakeToLong(id));
  }
  assert.throws(() => jsonSafe({ guild: 1516046884609720350 }));
});
