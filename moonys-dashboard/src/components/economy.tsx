"use client";

import { useState, type FormEvent } from "react";
import { api, Dialog, Empty, formatNumber, formatTime, label, Loading, Notice, obj, Pager, rows, useData, type Row } from "./ui";

function total(wallet: unknown, bank: unknown): string {
  try { return (BigInt(label(wallet, "0")) + BigInt(label(bank, "0"))).toString(); } catch { return "0"; }
}

function AdjustDialog({ guild, user, onClose, onSaved }: { guild: string; user: Row; onClose: () => void; onSaved: () => void }) {
  const [field, setField] = useState("wallet");
  const [action, setAction] = useState("add");
  const [amount, setAmount] = useState("0");
  const [reason, setReason] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function save() {
    setBusy(true); setError("");
    try {
      await api("economy", { method: "PATCH", body: JSON.stringify({ guild, userId: label(user.id), field, action, amount: Number(amount), reason }) });
      onSaved();
    } catch (err) { setError(err instanceof Error ? err.message : "Không thể cập nhật."); }
    finally { setBusy(false); }
  }
  return <Dialog title="Chỉnh điểm thành viên" onClose={onClose}><p className="muted">Thành viên <code>{label(user.id)}</code></p>{confirming ? <><p>Bạn xác nhận {action === "set" ? "đặt" : action === "add" ? "cộng" : "trừ"} <strong>{formatNumber(amount)}</strong> điểm {field === "wallet" ? "trong ví" : "ngân hàng"}?</p><p className="muted">Lý do: {reason}</p><Notice message={error} error /><div className="form-actions"><button type="button" className="outline" onClick={() => setConfirming(false)}>Quay lại</button><button className="primary compact" disabled={busy} onClick={save}>{busy ? "Đang lưu…" : "Xác nhận"}</button></div></> : <form className="form" onSubmit={(event: FormEvent<HTMLFormElement>) => { event.preventDefault(); setConfirming(true); }}><label>Vị trí<select value={field} onChange={event => setField(event.target.value)}><option value="wallet">Ví</option><option value="bank">Ngân hàng</option></select></label><label>Thao tác<select value={action} onChange={event => setAction(event.target.value)}><option value="set">Đặt mới</option><option value="add">Cộng thêm</option><option value="remove">Trừ bớt</option></select></label><label>Số điểm<input type="number" min="0" max="100000000000" step="1" required value={amount} onChange={event => setAmount(event.target.value)} /></label><label>Lý do<textarea minLength={3} maxLength={200} required rows={3} value={reason} onChange={event => setReason(event.target.value)} /></label><button className="primary compact">Tiếp tục</button></form>}</Dialog>;
}

export function Economy({ guild }: { guild: string }) {
  const [tab, setTab] = useState("wallet");
  const [page, setPage] = useState(1);
  const [input, setInput] = useState("");
  const [search, setSearch] = useState("");
  const [editing, setEditing] = useState<Row | null>(null);
  const [message, setMessage] = useState("");
  const { data, loading, error, refresh } = useData(guild ? `economy?guild=${encodeURIComponent(guild)}&type=${tab}&page=${page}&search=${encodeURIComponent(search)}` : null);
  function choose(value: string) { setTab(value); setPage(1); setInput(""); setSearch(""); setMessage(""); }
  return <><div className="page-title"><p className="eyebrow">MOONCOIN & CỘNG ĐỒNG</p><h2>Thành viên & điểm</h2><p className="muted">Theo dõi điểm và hồ sơ cặp đôi trong server.</p></div><div className="tabs"><button className={tab === "wallet" ? "tab active" : "tab"} onClick={() => choose("wallet")}>Thành viên</button><button className={tab === "couple" ? "tab active" : "tab"} onClick={() => choose("couple")}>Cặp đôi</button></div><section className="card table-card"><div className="section-head"><div><h2>{tab === "wallet" ? "Danh sách thành viên" : "Danh sách cặp đôi"}</h2><p className="muted">Dữ liệu đồng bộ từ MongoDB.</p></div>{tab === "wallet" && <form className="search-form" onSubmit={event => { event.preventDefault(); setPage(1); setSearch(input.trim()); }}><input value={input} onChange={event => setInput(event.target.value)} placeholder="Tìm theo ID thành viên" aria-label="Tìm theo ID thành viên" /><button className="outline">Tìm</button></form>}</div><Notice message={message} />{loading ? <Loading /> : error ? <Notice message={error} error /> : rows(data.rows).length ? <><div className="table-wrap"><table><thead>{tab === "wallet" ? <tr><th>Thành viên</th><th>Ví</th><th>Ngân hàng</th><th>Tổng điểm</th><th>Streak</th><th>Cấp / XP</th><th /></tr> : <tr><th>Thành viên</th><th>Ngân hàng chung</th><th>Love points</th><th>Nhà</th><th>Ngày kết hôn</th></tr>}</thead><tbody>{rows(data.rows).map(row => tab === "wallet" ? <tr key={label(row.id)}><td><code>{label(row.id)}</code></td><td>{formatNumber(row.balance ?? row.wallet)}</td><td>{formatNumber(row.bank)}</td><td>{formatNumber(total(row.balance ?? row.wallet, row.bank))}</td><td>{formatNumber(row.streak ?? row.daily_streak)}</td><td>{formatNumber(obj(row.levelData).level ?? row.level)} · {formatNumber(obj(row.levelData).xp ?? row.xp)} XP</td><td><button className="text-button" onClick={() => setEditing(row)}>Chỉnh điểm</button></td></tr> : <tr key={label(row.id)}><td>{Array.isArray(row.partners) ? row.partners.map(String).join(" · ") : "—"}</td><td>{formatNumber(row.bank)}</td><td>{formatNumber(row.love_points)}</td><td>{formatNumber(row.tier)}</td><td>{formatTime(row.married_at)}</td></tr>)}</tbody></table></div><Pager page={Number(data.page || 1)} total={Number(data.total || 0)} onChange={setPage} /></> : <Empty>Không tìm thấy dữ liệu phù hợp.</Empty>}</section>{editing && <AdjustDialog guild={guild} user={editing} onClose={() => setEditing(null)} onSaved={() => { setEditing(null); setMessage("Đã cập nhật và ghi nhật ký."); refresh(); }} />}</>;
}
