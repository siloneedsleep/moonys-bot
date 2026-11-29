"use client";

import { useState, type FormEvent } from "react";
import { api, Badge, Dialog, Empty, label, Loading, Notice, obj, Pager, rows, statusLabel, statusTone, useData, type Row } from "./ui";

type Rule = { trigger: string; match_mode: string; response_text: string; use_embed: boolean; reply_to_message: boolean; delete_trigger: boolean; cooldown_seconds: number; enabled: boolean };
const blank: Rule = { trigger: "", match_mode: "contains", response_text: "", use_embed: false, reply_to_message: true, delete_trigger: false, cooldown_seconds: 5, enabled: true };
function toRule(row: Row): Rule {
  return { trigger: label(row.trigger, ""), match_mode: label(row.match_mode, "contains"), response_text: label(row.response_text, ""), use_embed: Boolean(row.use_embed), reply_to_message: row.reply_to_message !== false, delete_trigger: Boolean(row.delete_trigger), cooldown_seconds: Number(row.cooldown_seconds ?? 5), enabled: row.enabled !== false };
}

function RuleDialog({ guild, existing, onClose, onSaved }: { guild: string; existing: Row | null; onClose: () => void; onSaved: () => void }) {
  const [rule, setRule] = useState<Rule>(existing ? toRule(existing) : blank);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true); setError("");
    try {
      await api("automation", { method: "POST", body: JSON.stringify(existing ? { guild, action: "update", ruleId: label(existing.rule_id), rule } : { guild, action: "create", rule }) });
      onSaved();
    } catch (err) { setError(err instanceof Error ? err.message : "Không thể lưu."); }
    finally { setBusy(false); }
  }
  return <Dialog title={existing ? "Chỉnh sửa quy tắc" : "Tạo quy tắc"} onClose={onClose}><form className="form" onSubmit={save}><label>Từ khóa / mẫu<input required maxLength={200} value={rule.trigger} onChange={event => setRule(current => ({ ...current, trigger: event.target.value }))} /></label><label>Kiểu khớp<select value={rule.match_mode} onChange={event => setRule(current => ({ ...current, match_mode: event.target.value }))}><option value="contains">Chứa</option><option value="exact">Chính xác</option><option value="startswith">Bắt đầu bằng</option><option value="regex">Regex an toàn</option></select></label>{rule.match_mode === "regex" && <p className="muted hint">Để tránh mẫu gây treo, regex mới chỉ hỗ trợ tối đa một phép lặp và không lặp nhóm.</p>}<label>Phản hồi<textarea required maxLength={2000} rows={4} value={rule.response_text} onChange={event => setRule(current => ({ ...current, response_text: event.target.value }))} /></label><label>Thời gian chờ (giây)<input required type="number" min={0} max={86400} value={rule.cooldown_seconds} onChange={event => setRule(current => ({ ...current, cooldown_seconds: Number(event.target.value) }))} /></label><div className="toggle-list">{([["enabled", "Bật quy tắc"], ["use_embed", "Dùng khung"], ["reply_to_message", "Trả lời tin nhắn"], ["delete_trigger", "Xóa tin kích hoạt"]] as const).map(([key, title]) => <label className="toggle-field" key={key}><span>{title}</span><input type="checkbox" checked={rule[key]} onChange={event => setRule(current => ({ ...current, [key]: event.target.checked }))} /></label>)}</div><Notice message={error} error /><button className="primary compact" disabled={busy}>{busy ? "Đang lưu…" : "Lưu quy tắc"}</button></form></Dialog>;
}

function ConfirmDelete({ title, busy, error, onClose, onConfirm }: { title: string; busy: boolean; error: string; onClose: () => void; onConfirm: () => void }) {
  return <Dialog title="Xác nhận xóa" onClose={onClose}><p>{title}</p><Notice message={error} error /><div className="form-actions"><button className="outline" onClick={onClose}>Hủy</button><button className="danger-button" disabled={busy} onClick={onConfirm}>{busy ? "Đang xử lý…" : "Xóa"}</button></div></Dialog>;
}

function PanelDialog({ guild, panel, onClose, onSaved }: { guild: string; panel: Row; onClose: () => void; onSaved: () => void }) {
  const [style, setStyle] = useState(label(panel.ui_style, "buttons"));
  const [mode, setMode] = useState(label(panel.selection_mode, "multiple"));
  const [busy, setBusy] = useState(false), [error, setError] = useState("");
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true); setError("");
    try { await api("pickrole", { method: "POST", body: JSON.stringify({ guild, panelId: label(panel.id), action: "update", uiStyle: style, selectionMode: mode }) }); onSaved(); }
    catch (err) { setError(err instanceof Error ? err.message : "Không thể cập nhật."); }
    finally { setBusy(false); }
  }
  return <Dialog title="Chỉnh bảng vai trò" onClose={onClose}><p className="muted">{label(panel.title)} · ID {label(panel.id)}</p><form className="form" onSubmit={save}><label>Kiểu hiển thị<select value={style} onChange={event => setStyle(event.target.value)}><option value="buttons">Các nút</option><option value="select">Danh sách chọn</option></select></label><label>Chế độ chọn<select value={mode} onChange={event => setMode(event.target.value)}><option value="multiple">Nhiều vai trò</option><option value="unique">Một vai trò</option></select></label><p className="muted hint">Bot sẽ cập nhật tin nhắn Discord trước khi lưu trạng thái mới.</p><Notice message={error} error /><button className="primary compact" disabled={busy}>{busy ? "Đang gửi…" : "Lưu thay đổi"}</button></form></Dialog>;
}

export function Automation({ guild, owner = false }: { guild: string; owner?: boolean }) {
  const [tab, setTab] = useState("rules"), [search, setSearch] = useState(""), [page, setPage] = useState(1);
  const [edit, setEdit] = useState<Row | "new" | null>(null), [panelEdit, setPanelEdit] = useState<Row | null>(null);
  const [remove, setRemove] = useState<{ id: string; type: "rule" | "panel" } | null>(null), [busy, setBusy] = useState(false), [errorText, setErrorText] = useState(""), [message, setMessage] = useState("");
  const ruleData = useData(guild && tab === "rules" ? `automation?guild=${encodeURIComponent(guild)}` : null);
  const panelData = useData(guild && tab === "panels" ? `community?guild=${encodeURIComponent(guild)}&category=panels&page=${page}` : null);
  const current = tab === "rules" ? ruleData : panelData;
  const ruleRows = rows(ruleData.data.rules).filter(rule => `${label(rule.trigger, "")} ${label(rule.response_text, "")}`.toLocaleLowerCase("vi").includes(search.toLocaleLowerCase("vi")));
  async function toggle(rule: Row) {
    setBusy(true); setErrorText(""); setMessage("");
    try { await api("automation", { method: "POST", body: JSON.stringify({ guild, action: "toggle", ruleId: label(rule.rule_id), enabled: !toRule(rule).enabled }) }); ruleData.refresh(); setMessage("Đã cập nhật quy tắc."); }
    catch (err) { setErrorText(err instanceof Error ? err.message : "Không thể cập nhật."); }
    finally { setBusy(false); }
  }
  async function deleteItem() {
    if (!remove) return;
    setBusy(true); setErrorText("");
    try {
      await api(remove.type === "rule" ? "automation" : "pickrole", { method: "POST", body: JSON.stringify(remove.type === "rule" ? { guild, action: "delete", ruleId: remove.id } : { guild, action: "delete", panelId: remove.id }) });
      setMessage(remove.type === "panel" ? "Đã gửi yêu cầu xóa bảng đến bot." : "Đã xóa quy tắc.");
      setRemove(null); current.refresh();
    } catch (err) { setErrorText(err instanceof Error ? err.message : "Không thể xóa."); }
    finally { setBusy(false); }
  }
  return <><div className="page-title"><p className="eyebrow">LÀM VIỆC NHẸ NHÀNG HƠN</p><h2>Tự động hóa</h2><p className="muted">Quản lý phản hồi tự động và các bảng vai trò.</p></div><div className="tabs"><button className={tab === "rules" ? "tab active" : "tab"} onClick={() => { setTab("rules"); setMessage(""); setErrorText(""); }}>AutoResponder</button><button className={tab === "panels" ? "tab active" : "tab"} onClick={() => { setTab("panels"); setMessage(""); setErrorText(""); }}>Pick Role</button></div><section className="card table-card"><div className="section-head"><div><h2>{tab === "rules" ? "Quy tắc phản hồi" : "Bảng vai trò"}</h2><p className="muted">{tab === "rules" ? "Bot kiểm tra nội dung và tự trả lời theo quy tắc." : "Thay đổi được bot đồng bộ lên Discord."}</p></div><div className="inline-controls">{tab === "rules" ? <><input placeholder="Tìm quy tắc" aria-label="Tìm quy tắc" value={search} onChange={event => setSearch(event.target.value)} /><button className="primary compact" onClick={() => setEdit("new")}>+ Tạo quy tắc</button></> : <button className="outline" onClick={panelData.refresh}>Làm mới</button>}</div></div><Notice message={message} /><Notice message={remove ? "" : errorText} error />{current.loading ? <Loading /> : current.error ? <Notice message={current.error} error /> : tab === "rules" ? ruleRows.length ? <div className="table-wrap"><table><thead><tr><th>Từ khóa</th><th>Kiểu</th><th>Phản hồi</th><th>Cooldown</th><th>Trạng thái</th><th /></tr></thead><tbody>{ruleRows.map(rule => <tr key={label(rule.rule_id)}><td>{label(rule.trigger)}</td><td><Badge>{label(rule.match_mode)}</Badge></td><td className="preview-cell">{label(rule.response_text)}</td><td>{label(rule.cooldown_seconds, "0")}s</td><td><button className="status-button" disabled={busy} onClick={() => toggle(rule)}><Badge tone={rule.enabled !== false ? "good" : "neutral"}>{rule.enabled !== false ? "Đang bật" : "Đang tắt"}</Badge></button></td><td><div className="row-actions"><button className="text-button" onClick={() => setEdit(rule)}>Sửa</button><button className="text-button danger-text" onClick={() => setRemove({ id: label(rule.rule_id), type: "rule" })}>Xóa</button></div></td></tr>)}</tbody></table></div> : <Empty>Chưa có quy tắc phù hợp.</Empty> : rows(panelData.data.rows).length ? <><div className="table-wrap"><table><thead><tr><th>Bảng</th><th>Kênh</th><th>Hiển thị</th><th>Chế độ</th><th>Vai trò</th><th>Trạng thái</th><th /></tr></thead><tbody>{rows(panelData.data.rows).map(panel => { const job = rows(panelData.data.jobs).find(item => label(item._id) === `pickrole/${guild}/${label(panel.id)}`); const state = label(job?.status, ""); return <tr key={label(panel.id)}><td>{label(panel.title)}<small className="table-sub">ID · {label(panel.id)}</small></td><td><code>{label(panel.channel_id)}</code></td><td>{label(panel.ui_style) === "select" ? "Danh sách" : "Nút"}</td><td>{label(panel.selection_mode) === "unique" ? "Một" : "Nhiều"}</td><td>{Array.isArray(panel.entries) ? panel.entries.map(entry => label(obj(entry).label, label(obj(entry).role_id))).join(", ") : "—"}</td><td>{state ? <Badge tone={statusTone(state)}>{statusLabel(state)}</Badge> : "—"}{state === "failed" && <small className="inline-error">{label(job?.result)}</small>}</td><td>{owner && !["queued", "processing"].includes(state) && <div className="row-actions"><button className="text-button" onClick={() => setPanelEdit(panel)}>Sửa</button><button className="text-button danger-text" onClick={() => setRemove({ id: label(panel.id), type: "panel" })}>Xóa</button></div>}</td></tr>; })}</tbody></table></div><Pager page={Number(panelData.data.page || 1)} total={Number(panelData.data.total || 0)} onChange={setPage} /></> : <Empty>Chưa có bảng vai trò.</Empty>}</section>{edit && <RuleDialog guild={guild} existing={edit === "new" ? null : edit} onClose={() => setEdit(null)} onSaved={() => { setEdit(null); setMessage("Đã lưu quy tắc; bot sẽ cập nhật trong vài giây."); ruleData.refresh(); }} />}{panelEdit && <PanelDialog guild={guild} panel={panelEdit} onClose={() => setPanelEdit(null)} onSaved={() => { setPanelEdit(null); setMessage("Đã gửi thay đổi đến bot. Nhấn Làm mới để xem kết quả."); panelData.refresh(); }} />}{remove && <ConfirmDelete title={remove.type === "rule" ? "Bạn muốn xóa quy tắc phản hồi này?" : "Bot sẽ xóa bảng vai trò trên Discord. Bạn xác nhận?"} busy={busy} error={errorText} onClose={() => { setRemove(null); setErrorText(""); }} onConfirm={deleteItem} />}</>;
}
