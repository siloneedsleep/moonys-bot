"use client";

import { useState, type FormEvent } from "react";
import { groups, type Field } from "../lib/config-fields";
import { api, Loading, Notice, obj, useData, type Row } from "./ui";

type FormValue = string | boolean;
function fieldValue(field: Field, raw: unknown): FormValue {
  if (field.kind === "color") {
    if (typeof raw === "number" && Number.isInteger(raw) && raw >= 0 && raw <= 0xffffff) return `#${raw.toString(16).padStart(6, "0").toUpperCase()}`;
    return typeof raw === "string" && /^#[0-9a-f]{6}$/i.test(raw) ? raw.toUpperCase() : String(field.default);
  }
  if (field.kind === "bool") return typeof raw === "boolean" ? raw : Boolean(field.default);
  if (field.kind === "ids" || field.kind === "words") return Array.isArray(raw) ? raw.map(String).join("\n") : String(raw ?? field.default);
  if (field.kind === "id" && (!raw || raw === "0")) return "";
  return String(raw ?? field.default);
}

export function ConfigEditor({ guild, group, owner }: { guild: string; group: string; owner: boolean }) {
  const { data, loading, error } = useData(guild ? `config?guild=${encodeURIComponent(guild)}&group=${group}` : null);
  if (loading) return <Loading />;
  if (error) return <Notice message={error} error />;
  const initial = obj(data.values);
  if (!Object.keys(initial).length) return <Loading />;
  return <ConfigForm key={`${guild}-${group}`} guild={guild} group={group} owner={owner} initial={initial} />;
}

function ConfigForm({ guild, group, owner, initial }: { guild: string; group: string; owner: boolean; initial: Row }) {
  const spec = groups[group];
  const [values, setValues] = useState<Record<string, FormValue>>(() => Object.fromEntries(spec.fields.map(field => [field.path, fieldValue(field, initial[field.path])])));
  const [original, setOriginal] = useState<Record<string, FormValue>>(values);
  const [message, setMessage] = useState("");
  const [failed, setFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setMessage(""); setFailed(false);
    const changed = Object.fromEntries(spec.fields.filter(field => values[field.path] !== original[field.path]).map(field => [field.path, field.kind === "integer" || field.kind === "decimal" ? Number(values[field.path]) : values[field.path]]));
    if (!Object.keys(changed).length) { setMessage("Không có thay đổi để lưu."); return; }
    setSaving(true);
    try {
      await api("config", { method: "PATCH", body: JSON.stringify({ guildId: guild, group, values: changed }) });
      setOriginal({ ...values });
      setMessage("Đã lưu. Bot sẽ cập nhật cấu hình trong vài giây.");
    } catch (err) { setFailed(true); setMessage(err instanceof Error ? err.message : "Không thể lưu."); }
    finally { setSaving(false); }
  }
  return <form className="card settings-form" onSubmit={save}><div className="section-head"><div><h2>{spec.label}</h2><p className="muted">Chỉ các trường bạn thay đổi mới được cập nhật.</p></div></div><div className="form-grid">{spec.fields.map(field => {
    const value = values[field.path] ?? field.default;
    const locked = !owner && (["security", "booster", "leveling"].includes(group) || field.path === "greeter.auto_role_ids" || field.path === "banned_user_ids");
    if (field.kind === "bool") return <label className="toggle-field" key={field.path}><span>{field.label}</span><input type="checkbox" checked={Boolean(value)} disabled={locked} onChange={event => setValues(current => ({ ...current, [field.path]: event.target.checked }))} /></label>;
    const props = { id: `field-${group}-${field.path}`, value: String(value), disabled: locked, onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) => setValues(current => ({ ...current, [field.path]: event.target.value })) };
    return <label className={field.kind === "ids" || field.kind === "words" || (field.kind === "text" && (field.max ?? 0) > 256) ? "wide" : ""} key={field.path}><span>{field.label}{locked ? " · Chỉ owner" : ""}</span>{field.kind === "enum" ? <select {...props}>{field.options?.map(option => <option value={option} key={option}>{option}</option>)}</select> : field.kind === "ids" || field.kind === "words" || (field.kind === "text" && (field.max ?? 0) > 256) ? <textarea {...props} rows={3} placeholder={field.kind === "ids" ? "Mỗi ID một dòng" : undefined} /> : <input {...props} type={field.kind === "integer" || field.kind === "decimal" ? "number" : "text"} step={field.kind === "decimal" ? "any" : undefined} min={field.min} max={field.kind === "integer" || field.kind === "decimal" ? field.max : undefined} maxLength={field.kind !== "integer" && field.kind !== "decimal" ? field.max : undefined} placeholder={field.kind === "id" ? "Để trống nếu không dùng" : field.kind === "color" ? "#RRGGBB" : undefined} />}</label>;
  })}</div><Notice message={message} error={failed} /><div className="form-actions"><button className="primary compact" disabled={saving || (["security", "booster", "leveling"].includes(group) && !owner)}>{saving ? "Đang lưu…" : "Lưu thay đổi"}</button></div></form>;
}
