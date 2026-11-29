import { Long } from "mongodb";
import { z } from "zod";
import { groups, type Field } from "./config-fields";
import { snowflakeToLong } from "./snowflake";

export const configRequest = z.object({
  guildId: z.string().regex(/^[1-9]\d{16,19}$/),
  group: z.string().min(1).max(32),
  values: z.record(z.string(), z.unknown()),
}).strict();

function parseField(field: Field, raw: unknown): unknown {
  if (field.kind === "bool") {
    if (typeof raw !== "boolean") throw new Error(`${field.label}: giá trị không hợp lệ`);
    return raw;
  }
  if (field.kind === "integer" || field.kind === "decimal") {
    if (typeof raw !== "number" || !Number.isFinite(raw) || (field.kind === "integer" && !Number.isSafeInteger(raw)) || raw < (field.min ?? 0) || raw > (field.max ?? Number.MAX_SAFE_INTEGER)) throw new Error(`${field.label}: số ngoài giới hạn`);
    return raw;
  }
  if (typeof raw !== "string") throw new Error(`${field.label}: dữ liệu không hợp lệ`);
  const value = raw.trim();
  if (field.kind === "id") return value ? snowflakeToLong(value) : field.nullable ? null : 0;
  if (field.kind === "ids") {
    const parts = value ? value.split(/[\s,]+/).filter(Boolean) : [];
    if (parts.length > 100) throw new Error(`${field.label}: tối đa 100 ID`);
    return [...new Set(parts)].map(snowflakeToLong);
  }
  if (field.kind === "words") {
    const parts = value ? value.split(/[\n,]+/).map(word => word.trim()).filter(Boolean) : [];
    if (parts.length > (field.max ?? 100) || parts.some(word => word.length > 100)) throw new Error(`${field.label}: tối đa 100 từ, mỗi từ 100 ký tự`);
    return [...new Set(parts)];
  }
  if (field.kind === "color") {
    if (!/^#[0-9a-f]{6}$/i.test(value)) throw new Error(`${field.label}: dùng dạng #RRGGBB`);
    return Number.parseInt(value.slice(1), 16);
  }
  if (field.kind === "enum") {
    if (!field.options?.includes(value)) throw new Error(`${field.label}: lựa chọn không hợp lệ`);
    return value;
  }
  if (value.length > (field.max ?? 1500)) throw new Error(`${field.label}: nội dung quá dài`);
  if (field.kind === "url") {
    if (!value && field.nullable) return null;
    let parsed: URL;
    try { parsed = new URL(value); } catch { throw new Error(`${field.label}: URL không hợp lệ`); }
    if (!["https:", "http:"].includes(parsed.protocol) || parsed.username || parsed.password) throw new Error(`${field.label}: URL không hợp lệ`);
  }
  return value;
}

export function parseConfigChanges(group: string, values: Record<string, unknown>): Record<string, unknown> {
  if (!Object.hasOwn(groups, group)) throw new Error("Nhóm cấu hình không tồn tại");
  const fields = groups[group].fields;
  const keys = Object.keys(values);
  if (!keys.length || keys.length > fields.length) throw new Error("Không có thay đổi hợp lệ");
  return Object.fromEntries(keys.map(key => {
    const field = fields.find(item => item.path === key);
    if (!field) throw new Error("Trường cấu hình không được hỗ trợ");
    return [key, parseField(field, values[key])];
  }));
}

export function isLong(value: unknown): value is Long { return Long.isLong(value); }

export class InvalidLevelingConfig extends Error {}

export function validateLevelingBounds(current: Record<string, unknown>, changes: Record<string, unknown>): void {
  const minimum = changes.xp_per_message_min ?? current.xp_per_message_min ?? 15;
  const maximum = changes.xp_per_message_max ?? current.xp_per_message_max ?? 25;
  if (typeof minimum !== "number" || typeof maximum !== "number" || minimum > maximum) {
    throw new InvalidLevelingConfig("XP chat tối thiểu không được lớn hơn tối đa.");
  }
}
