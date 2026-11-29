"use client";

import { useEffect, useState, type ReactNode } from "react";

export type Row = Record<string, unknown>;
export function obj(value: unknown): Row { return value && typeof value === "object" && !Array.isArray(value) ? value as Row : {}; }
export function rows(value: unknown): Row[] { return Array.isArray(value) ? value.map(obj) : []; }
export function label(value: unknown, fallback = "—"): string {
  if (typeof value === "string") return value || fallback;
  if (typeof value === "number" || typeof value === "bigint") return String(value);
  if (typeof value === "boolean") return value ? "Bật" : "Tắt";
  return fallback;
}
export function formatNumber(value: unknown): string {
  try { return new Intl.NumberFormat("vi-VN").format(BigInt(label(value, "0"))); }
  catch { return label(value, "0"); }
}
export function formatTime(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  let date: Date;
  if (typeof value === "number") date = new Date(value < 1e12 ? value * 1000 : value);
  else if (typeof value === "string" && /^\d+$/.test(value)) { const num = Number(value); date = new Date(num < 1e12 ? num * 1000 : num); }
  else date = new Date(String(value));
  return Number.isNaN(date.getTime()) ? "—" : new Intl.DateTimeFormat("vi-VN", { timeZone: "Asia/Ho_Chi_Minh", dateStyle: "short", timeStyle: "short" }).format(date);
}

export async function api(path: string, options?: RequestInit): Promise<Row> {
  const response = await fetch(`/moonys/api/dashboard/${path}`, { cache: "no-store", ...options, headers: { ...(options?.body ? { "Content-Type": "application/json" } : {}), ...options?.headers } });
  let data: Row;
  try { data = obj(await response.json()); } catch { throw new Error("Máy chủ trả về dữ liệu không hợp lệ."); }
  if (!response.ok) throw new Error(label(data.error, "Không thể hoàn tất yêu cầu."));
  return data;
}

export function useData(path: string | null) {
  const [result, setResult] = useState<{ key: string; data: Row; error: string }>({ key: "", data: {}, error: "" });
  const [revision, setRevision] = useState(0);
  const key = path ? `${path}::${revision}` : "";
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    let alive = true;
    api(path, { signal: controller.signal }).then(data => { if (alive) setResult({ key, data, error: "" }); }).catch(err => { if (alive) setResult({ key, data: {}, error: err instanceof Error ? err.message : "Không thể tải dữ liệu." }); });
    return () => { alive = false; controller.abort(); };
  }, [path, key]);
  return { data: result.key === key ? result.data : {}, loading: Boolean(key) && result.key !== key, error: result.key === key ? result.error : "", refresh: () => setRevision(current => current + 1) };
}

export function Notice({ message, error = false }: { message: string; error?: boolean }) {
  return message ? <p className={error ? "notice error" : "notice success"} role="status">{message}</p> : null;
}
export function Loading() { return <div className="loading" role="status">Đang tải dữ liệu…</div>; }
export function Empty({ children = "Chưa có dữ liệu." }: { children?: ReactNode }) { return <p className="empty">{children}</p>; }
export function Badge({ children, tone = "neutral" }: { children: ReactNode; tone?: "neutral" | "good" | "warn" | "bad" }) { return <span className={`badge badge-${tone}`}>{children}</span>; }
export function statusTone(value: string): "neutral" | "good" | "warn" | "bad" {
  if (["open", "approved", "active", "sent"].includes(value)) return "good";
  if (["pending", "queued", "processing"].includes(value)) return "warn";
  if (["rejected", "cancelled", "deleted", "failed"].includes(value)) return "bad";
  return "neutral";
}
export function statusLabel(value: string): string {
  return ({ open: "Đang mở", closed: "Đã đóng", deleted: "Đã xóa", pending: "Chờ duyệt", approved: "Đã đăng", rejected: "Từ chối", active: "Đang diễn ra", ended: "Đã kết thúc", cancelled: "Đã hủy", queued: "Đang chờ", processing: "Đang xử lý", done: "Hoàn tất", failed: "Không thành công" } as Record<string, string>)[value] || value || "—";
}
export function Pager({ page, total, onChange }: { page: number; total: number; onChange: (page: number) => void }) {
  const pages = Math.max(1, Math.ceil(total / 20));
  return <div className="pager"><span>Trang {page} / {pages} · {total} mục</span><div><button className="outline" disabled={page <= 1} onClick={() => onChange(page - 1)}>← Trước</button><button className="outline" disabled={page >= pages} onClick={() => onChange(page + 1)}>Tiếp →</button></div></div>;
}
export function Dialog({ title, onClose, children }: { title: string; onClose: () => void; children: ReactNode }) {
  useEffect(() => {
    function onKey(event: KeyboardEvent) { if (event.key === "Escape") onClose(); }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return <div className="modal-backdrop" onMouseDown={event => { if (event.target === event.currentTarget) onClose(); }}><div className="modal card" role="dialog" aria-modal="true" aria-labelledby="dialog-title"><div className="modal-head"><h2 id="dialog-title">{title}</h2><button className="icon-button" aria-label="Đóng" onClick={onClose}>×</button></div>{children}</div></div>;
}
