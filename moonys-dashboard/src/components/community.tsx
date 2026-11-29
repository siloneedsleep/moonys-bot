"use client";

import { useState } from "react";
import { ConfigEditor } from "./config-editor";
import { api, Badge, Dialog, Empty, formatNumber, formatTime, label, Loading, Notice, obj, Pager, rows, statusLabel, statusTone, useData, type Row } from "./ui";

function confessionId(value: unknown): string {
  try { return BigInt(label(value, "0")).toString(16).padStart(10, "0"); } catch { return ""; }
}

function Presets({ value }: { value: unknown }) {
  const presets = Object.entries(obj(value));
  if (!presets.length) return <span className="muted">Chưa có mẫu tùy chỉnh.</span>;
  return <div className="preset-list">{presets.map(([name, raw]) => <details key={name}><summary>{name}</summary><dl>{Object.entries(obj(raw)).map(([key, item]) => <div key={key}><dt>{key}</dt><dd>{label(item)}</dd></div>)}</dl></details>)}</div>;
}

function ReviewDialog({ guild, entry, action, onClose, onSaved }: { guild: string; entry: Row; action: "approve" | "reject"; onClose: () => void; onSaved: () => void }) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function submit() {
    setBusy(true); setError("");
    try {
      await api("confession-action", { method: "POST", body: JSON.stringify({ guild, confessionId: confessionId(entry.id), action, reason }) });
      onSaved();
    } catch (err) { setError(err instanceof Error ? err.message : "Không thể gửi yêu cầu."); }
    finally { setBusy(false); }
  }
  return <Dialog title={action === "approve" ? "Duyệt confession" : "Từ chối confession"} onClose={onClose}><p>Bạn muốn {action === "approve" ? "duyệt và đăng" : "từ chối"} bài của <strong>{label(entry.author_hash)}</strong>?</p><div className="quote">{label(entry.content)}</div>{action === "reject" && <label className="form-label">Lý do (tùy chọn)<textarea rows={3} maxLength={500} value={reason} onChange={event => setReason(event.target.value)} /></label>}<p className="muted hint">Bot sẽ thực hiện thao tác trên Discord và cập nhật trạng thái sau đó.</p><Notice message={error} error /><div className="form-actions"><button className="outline" onClick={onClose}>Hủy</button><button className={action === "reject" ? "danger-button" : "primary compact"} disabled={busy} onClick={submit}>{busy ? "Đang gửi…" : "Xác nhận"}</button></div></Dialog>;
}

export function Community({ guild, owner }: { guild: string; owner: boolean }) {
  const [tab, setTab] = useState("tickets");
  const [status, setStatus] = useState("");
  const [page, setPage] = useState(1);
  const [review, setReview] = useState<{ entry: Row; action: "approve" | "reject" } | null>(null);
  const [message, setMessage] = useState("");
  const { data, loading, error, refresh } = useData(guild ? `community?guild=${encodeURIComponent(guild)}&category=${tab}&status=${status}&page=${page}` : null);
  function choose(value: string) { setTab(value); setStatus(""); setPage(1); setMessage(""); }
  const statuses = tab === "tickets" ? [["open", "Đang mở"], ["closed", "Đã đóng"], ["deleted", "Đã xóa"]] : tab === "confessions" ? [["pending", "Chờ duyệt"], ["approved", "Đã đăng"], ["rejected", "Đã từ chối"], ["deleted", "Đã xóa"]] : [["active", "Đang diễn ra"], ["ended", "Đã kết thúc"], ["cancelled", "Đã hủy"]];
  const jobs = rows(data.jobs);
  return <><div className="page-title"><p className="eyebrow">KẾT NỐI MỌI NGƯỜI</p><h2>Cộng đồng</h2><p className="muted">Theo dõi hỗ trợ, confession và sự kiện của server.</p></div><div className="tabs">{[["tickets", "Ticket"], ["confessions", "Confession"], ["giveaways", "Giveaway"]].map(([key, title]) => <button className={tab === key ? "tab active" : "tab"} onClick={() => choose(key)} key={key}>{title}</button>)}</div><section className="card table-card"><div className="section-head"><div><h2>{tab === "tickets" ? "Ticket gần đây" : tab === "confessions" ? "Confession" : "Sự kiện"}</h2><p className="muted">Trạng thái và nội dung lấy trực tiếp từ bot.</p></div><div className="inline-controls"><select value={status} aria-label="Lọc trạng thái" onChange={event => { setStatus(event.target.value); setPage(1); }}><option value="">Tất cả trạng thái</option>{statuses.map(([key, value]) => <option key={key} value={key}>{value}</option>)}</select><button className="outline" onClick={refresh}>Làm mới</button></div></div><Notice message={message} />{loading ? <Loading /> : error ? <Notice message={error} error /> : rows(data.rows).length ? <><div className="table-wrap"><table><thead>{tab === "tickets" ? <tr><th>Ticket</th><th>Danh mục</th><th>Người mở</th><th>Staff</th><th>Đánh giá</th><th>Trạng thái</th><th>Thời gian</th></tr> : tab === "confessions" ? <tr><th>Mã ẩn danh</th><th>Nội dung</th><th>Phản hồi</th><th>Trạng thái</th><th>Thời gian</th><th /></tr> : <tr><th>Phần thưởng</th><th>Người thắng</th><th>Người tham gia</th><th>Kết thúc</th><th>Trạng thái</th></tr>}</thead><tbody>{rows(data.rows).map((row, index) => {
    const state = label(row.status, "");
    const id = label(row.id, String(index));
    const job = jobs.find(item => label(item._id) === `confession/${guild}/${confessionId(row.id)}`);
    const jobState = label(job?.status, "");
    return tab === "tickets" ? <tr key={id}><td>#{formatNumber(row.ticket_number)}</td><td>{label(row.category_key)}</td><td><code>{label(row.opener_id)}</code></td><td><code>{label(row.claimed_by_id)}</code></td><td>{row.rating ? `${label(row.rating)} / 5 ★` : "—"}</td><td><Badge tone={statusTone(state)}>{statusLabel(state)}</Badge></td><td>{formatTime(row.created_at)}</td></tr> : tab === "confessions" ? <tr key={id}><td><strong>{label(row.author_hash)}</strong></td><td className="preview-cell">{label(row.content)}</td><td>{formatNumber(row.reply_count)}</td><td><Badge tone={statusTone(jobState === "queued" || jobState === "processing" ? jobState : state)}>{statusLabel(jobState === "queued" || jobState === "processing" ? jobState : state)}</Badge>{jobState === "failed" && <small className="inline-error">{label(job?.result)}</small>}</td><td>{formatTime(row.created_at)}</td><td>{state === "pending" && !["queued", "processing"].includes(jobState) && <div className="row-actions"><button className="text-button" onClick={() => setReview({ entry: row, action: "approve" })}>Duyệt</button><button className="text-button danger-text" onClick={() => setReview({ entry: row, action: "reject" })}>Từ chối</button></div>}</td></tr> : <tr key={id}><td>{label(row.prize)}</td><td>{formatNumber(row.winners_count)}</td><td>{Object.keys(obj(row.entrants)).length}</td><td>{formatTime(row.ends_at)}</td><td><Badge tone={statusTone(state)}>{statusLabel(state)}</Badge></td></tr>;
  })}</tbody></table></div><Pager page={Number(data.page || 1)} total={Number(data.total || 0)} onChange={setPage} /></> : <Empty>Không có mục nào phù hợp.</Empty>}</section>{tab === "giveaways" && <section className="card inset"><h2>Mẫu sự kiện đã lưu</h2><Presets value={data.presets} /></section>}{tab === "tickets" && <div className="inset"><ConfigEditor key={`${guild}-ticket`} guild={guild} group="ticket" owner={owner} /></div>}{tab === "confessions" && <div className="inset"><ConfigEditor key={`${guild}-confession`} guild={guild} group="confession" owner={owner} /></div>}{review && <ReviewDialog guild={guild} entry={review.entry} action={review.action} onClose={() => setReview(null)} onSaved={() => { setReview(null); setMessage("Đã gửi yêu cầu đến bot. Nhấn Làm mới để xem kết quả."); refresh(); }} />}</>;
}
