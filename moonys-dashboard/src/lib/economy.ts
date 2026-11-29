import { Long } from "mongodb";

export const MAX_ADJUSTMENT = 100_000_000_000;

export function asInteger(value: unknown): number {
  if (Long.isLong(value)) {
    const number = Number(value.toString());
    if (!Number.isSafeInteger(number)) throw new RangeError("Số dư vượt giới hạn an toàn.");
    return Math.max(0, number);
  }
  if (typeof value === "number" && Number.isSafeInteger(value)) return Math.max(0, value);
  if (typeof value === "undefined" || value === null) return 0;
  throw new RangeError("Số dư không hợp lệ.");
}

export function adjustAmount(current: number, action: "set" | "add" | "remove", amount: number): number {
  if (!Number.isSafeInteger(current) || current < 0 || !Number.isSafeInteger(amount) || amount < 0 || amount > MAX_ADJUSTMENT) throw new RangeError("Số điểm không hợp lệ.");
  if (action === "set") return amount;
  if (action === "add") return Math.min(MAX_ADJUSTMENT, current + amount);
  return Math.max(0, current - amount);
}
