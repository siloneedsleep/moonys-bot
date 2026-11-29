import { Long } from "mongodb";

/** MongoDB stores Discord IDs as signed 64-bit BSON integers, not JS numbers. */
export function snowflakeToLong(value: string): Long {
  if (!/^[1-9]\d{16,19}$/.test(value)) throw new TypeError("Invalid Discord ID");
  const id = BigInt(value);
  if (id > 0x7fffffffffffffffn) throw new RangeError("Discord ID exceeds BSON int64");
  return Long.fromString(value);
}

/** Convert BSON integers to strings before serializing an API response. */
export function jsonSafe(value: unknown): unknown {
  if (Long.isLong(value)) return value.toString();
  if (typeof value === "bigint") return value.toString();
  if (typeof value === "number" && Number.isInteger(value) && !Number.isSafeInteger(value)) {
    throw new RangeError("Unsafe integer received from MongoDB");
  }
  if (Array.isArray(value)) return value.map(jsonSafe);
  if (value !== null && typeof value === "object" && Object.getPrototypeOf(value) === Object.prototype) {
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, jsonSafe(item)]));
  }
  return value;
}
