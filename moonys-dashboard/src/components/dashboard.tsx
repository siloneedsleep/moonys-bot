"use client";

import Link from "next/link";
import { Activity, BookOpen, ChevronDown, Headphones, LayoutDashboard, Menu, MessageSquareText, Settings2, ShieldCheck, UsersRound, WalletCards, WandSparkles, X } from "lucide-react";
import { useEffect, useState } from "react";
import { Logout } from "../app/sign-out";
import { ConfigEditor } from "./config-editor";
import { Economy } from "./economy";
import { Community } from "./community";
import { Automation } from "./automation";
import { SettingsPanel } from "./settings";
import { PulseSnapshot } from "./pulse";
import { Badge, Empty, formatNumber, formatTime, label, Loading, Notice, obj, rows, useData } from "./ui";

export type Section = "overview" | "security" | "config" | "economy" | "community" | "automation" | "settings";
const navigation = [
  { key: "overview", title: "Tổng quan", href: "/", icon: LayoutDashboard },
  { key: "security", title: "Bảo mật", href: "/security", icon: ShieldCheck },
  { key: "config", title: "Cấu hình server", href: "/config", icon: Settings2 },
  { key: "economy", title: "Thành viên & điểm", href: "/economy", icon: WalletCards },
  { key: "community", title: "Cộng đồng", href: "/community", icon: UsersRound },
  { key: "automation", title: "Tự động hóa", href: "/automation", icon: WandSparkles },
  { key: "settings", title: "Cài đặt", href: "/settings", icon: BookOpen },
] as const;

function DatabaseStatus() {
  const [health, setHealth] = useState<{ ok: boolean; latencyMs?: number } | null>(null);
  useEffect(() => {
    let active = true;
    const check = async () => {
      try {
        const response = await fetch("/moonys/api/health", { cache: "no-store" });
        const data = await response.json();
        if (active) setHealth({ ok: response.ok && data.ok === true, latencyMs: data.latencyMs });
      } catch { if (active) setHealth({ ok: false }); }
    };
    void check();
    const timer = window.setInterval(check, 60000);
    return () => { active = false; window.clearInterval(timer); };
  }, []);
  return <span className="db-status"><span aria-hidden="true">{health?.ok ? "🟢" : "⚪"}</span> {health === null ? "Đang kiểm tra" : health.ok ? `Đã kết nối · ${health.latencyMs ?? 0}ms` : "Mất kết nối"}</span>;
}

function sum(a: unknown, b: unknown): string {
  try { return (BigInt(label(a, "0")) + BigInt(label(b, "0"))).toString(); } catch { return "0"; }
}

function Overview({ guild, username }: { guild: string; username: string }) {
  const { data, loading, error } = useData(guild ? `overview?guild=${encodeURIComponent(guild)}` : null);
  const pulse = useData(guild ? `pulse?guild=${encodeURIComponent(guild)}` : null);
  if (loading) return <><Loading /><PulseSnapshot guild={guild} {...pulse} /></>;
  if (error) return <><Notice message={error} error /><PulseSnapshot guild={guild} {...pulse} /></>;
  const security = obj(data.security);
  const stats = [
    { label: "Thành viên MoonCoin", value: formatNumber(data.wallets), detail: `${formatNumber(sum(data.walletTotal, data.bankTotal))} điểm đang lưu thông`, icon: WalletCards },
    { label: "Cặp đôi", value: formatNumber(data.couples), detail: "Cặp đôi trong cộng đồng", icon: UsersRound },
    { label: "Ticket đang mở", value: formatNumber(data.openTickets), detail: `${formatNumber(data.tickets)} ticket · ${data.ticketAverage === null ? "Chưa có đánh giá" : `${Number(data.ticketAverage).toFixed(1)} / 5 sao`}`, icon: Headphones },
    { label: "Confession chờ duyệt", value: formatNumber(data.pendingConfessions), detail: `${formatNumber(data.approvedConfessions)} bài đã đăng`, icon: MessageSquareText },
  ];
  return <><section className="hero"><div><p className="eyebrow">XIN CHÀO, {username.toUpperCase()}</p><h2>Cộng đồng của bạn,<br /><span>trong tầm tay.</span></h2><p className="muted">Theo dõi hoạt động và quản lý Moonys từ một nơi.</p></div><div className="hero-orbit"><span>✦</span></div></section><section className="metrics">{stats.map(item => <article className="metric-card card" key={item.label}><div className="metric-head"><span>{item.label}</span><span className="metric-icon"><item.icon size={17} /></span></div><p className="metric">{item.value}</p><p className="metric-detail">{item.detail}</p></article>)}</section><PulseSnapshot guild={guild} {...pulse} /><div className="two-column"><section className="card"><div className="section-head"><div><p className="eyebrow">TRẠNG THÁI SERVER</p><h2>Bảo mật & vận hành</h2></div><Link href="/security" className="text-link">Chi tiết →</Link></div><div className="status-grid">{[["Anti-Raid", security.raid], ["Anti-Nuke", security.nuke], ["Anti-Scam", security.scam], ["Xác minh", security.verify], ["Panic", security.panic]].map(([name, enabled]) => <div className="status-row" key={String(name)}><span>{String(name)}</span><Badge tone={enabled ? "good" : "neutral"}>{enabled ? "Đang bật" : "Đang tắt"}</Badge></div>)}</div><div className="mini-stats"><span><Headphones size={15} /> {formatNumber(data.voiceRooms)} phòng voice</span><span><WandSparkles size={15} /> {formatNumber(data.autoRules)} quy tắc</span><span><Activity size={15} /> {formatNumber(data.pickPanels)} bảng vai trò</span></div></section><section className="card"><div className="section-head"><div><p className="eyebrow">HOẠT ĐỘNG GẦN ĐÂY</p><h2>Nhật ký dashboard</h2></div><Link href="/settings" className="text-link">Xem tất cả →</Link></div>{rows(data.logs).length ? <div className="activity-list">{rows(data.logs).map((entry, index) => <div className="activity-item" key={label(entry._id, String(index))}><span className="activity-dot" /><div><strong>{label(entry.actor)}</strong> · {label(entry.action)}<small>{formatTime(entry.created_at)}</small></div></div>)}</div> : <Empty>Chưa có thay đổi nào từ dashboard.</Empty>}</section></div></>;
}

function Security({ guild, owner }: { guild: string; owner: boolean }) {
  const { data, loading, error } = useData(guild ? `overview?guild=${encodeURIComponent(guild)}` : null);
  const status = obj(data.security);
  return <><div className="page-title"><p className="eyebrow">BẢO VỆ CỘNG ĐỒNG</p><h2>Bảo mật & chống raid</h2><p className="muted">Theo dõi các lớp bảo vệ và cấu hình kênh cho server.</p></div>{loading ? <Loading /> : error ? <Notice message={error} error /> : <div className="security-strip card"><span>Xác minh: <Badge tone={status.verify ? "good" : "neutral"}>{status.verify ? "Đã kích hoạt" : "Chưa kích hoạt"}</Badge></span><span>Panic: <Badge tone={status.panic ? "bad" : "good"}>{status.panic ? "Đang bật" : "Bình thường"}</Badge></span></div>}<ConfigEditor key={`${guild}-security`} guild={guild} group="security" owner={owner} /><p className="muted hint">Để bật hoặc tắt cổng xác minh và thay đổi quyền kênh, dùng `/start` hoặc `/security-whitelist` trong Discord.</p></>;
}

function ServerConfig({ guild, owner, initialTab }: { guild: string; owner: boolean; initialTab?: string }) {
  const tabs = [["server", "Chung"], ["greeter", "Chào mừng"], ["birthday", "Sinh nhật"], ["booster", "Booster"], ["leveling", "Cấp độ"], ["audit", "Nhật ký"], ["voice", "Voice tạm"]];
  const [tab, setTab] = useState(() => tabs.some(([key]) => key === initialTab) ? initialTab as string : "server");
  return <><div className="page-title"><p className="eyebrow">CÀI ĐẶT MÁY CHỦ</p><h2>Server & tiện ích</h2><p className="muted">Điều chỉnh các tiện ích Moonys cho cộng đồng của bạn.</p></div><div className="tabs" role="tablist">{tabs.map(([key, name]) => <button role="tab" aria-selected={tab === key} className={tab === key ? "tab active" : "tab"} onClick={() => setTab(key)} key={key}>{name}</button>)}</div>{tab === "audit" && <p className="muted hint">Bot chỉ gửi nhật ký đến kênh mà @everyone không thể xem.</p>}{tab === "booster" && <p className="muted hint">Biến mẫu: {"{user}"}, {"{username}"}, {"{server}"}, {"{boost_count}"}, {"{boost_tier}"}, {"{booster_role}"}, {"{reward_coin}"}, {"{xp_multiplier}"}. Chỉ chủ server được lưu thay đổi.</p>}{tab === "leveling" && <p className="muted hint">Cấu hình vai trò thưởng an toàn bằng /levelconfig trong Discord. Chỉ chủ server được lưu thay đổi.</p>}<ConfigEditor key={`${guild}-${tab}`} guild={guild} group={tab} owner={owner} /></>;
}

export function Dashboard({ section, username, role, initialConfigTab }: { section: Section; username: string; role: "owner" | "staff"; initialConfigTab?: string }) {
  const { data, loading, error } = useData("guilds");
  const guilds = Array.isArray(data.guilds) ? data.guilds.map(String) : [];
  const [selectedGuild, setSelectedGuild] = useState(() => {
    if (typeof window === "undefined") return "";
    try { return window.localStorage.getItem("moonys-active-guild") || ""; } catch { return ""; }
  });
  const [open, setOpen] = useState(false);
  const guild = guilds.includes(selectedGuild) ? selectedGuild : guilds[0] || "";
  function changeGuild(value: string) { if (guilds.includes(value)) { setSelectedGuild(value); try { window.localStorage.setItem("moonys-active-guild", value); } catch { /* Selection still works in this tab. */ } } }
  const title = navigation.find(item => item.key === section)?.title || "Moonys";
  return <div className="shell"><aside className={open ? "sidebar open" : "sidebar"}><div className="brand"><span className="brandmark small">✦</span><div><strong>Moonys</strong><small>CONTROL CENTER</small></div><button className="mobile-close icon-button" aria-label="Đóng menu" onClick={() => setOpen(false)}><X size={18} /></button></div><p className="nav-label">KHÔNG GIAN LÀM VIỆC</p><nav className="sidebar-nav">{navigation.map(item => <Link key={item.key} href={item.href} className={section === item.key ? "nav-item active" : "nav-item"} onClick={() => setOpen(false)}><item.icon size={18} /><span>{item.title}</span></Link>)}</nav><div className="aside-foot"><span>✦</span><div>Moonys Community<small>Đồng hành cùng cộng đồng</small></div></div></aside>{open && <button className="sidebar-overlay" aria-label="Đóng menu" onClick={() => setOpen(false)} />}<main className="workspace"><header className="topbar"><div className="heading"><button className="mobile-menu icon-button" aria-label="Mở menu" aria-expanded={open} onClick={() => setOpen(true)}><Menu size={21} /></button><div><span className="eyebrow">MOONYS / {title.toUpperCase()}</span><h1>{title}</h1></div></div><div className="actions"><DatabaseStatus /><label className="guild-select"><span>SERVER</span><select value={guild} disabled={!guilds.length} onChange={event => changeGuild(event.target.value)} aria-label="Chọn server">{!guilds.length && <option value="">Chưa có server</option>}{guilds.map(id => <option key={id} value={id}>Server · {id}</option>)}</select><ChevronDown size={14} /></label><div className="user-chip"><span>{username.slice(0, 1).toUpperCase()}</span><div>{username}<small>{role === "owner" ? "Owner" : "Staff"}</small></div></div><Logout /></div></header>{loading && !guild ? <Loading /> : error ? <Notice message={error} error /> : !guild ? <section className="card no-guild"><h2>Chưa có server nào</h2><p className="muted">Hãy cấu hình Moonys trong Discord trước để server xuất hiện ở đây.</p>{section === "settings" && <SettingsPanel guild="" owner={role === "owner"} />}</section> : section === "overview" ? <Overview guild={guild} username={username} /> : section === "security" ? <Security guild={guild} owner={role === "owner"} /> : section === "config" ? <ServerConfig key={`${guild}-${initialConfigTab || "server"}`} guild={guild} owner={role === "owner"} initialTab={initialConfigTab} /> : section === "economy" ? <Economy guild={guild} /> : section === "community" ? <Community guild={guild} owner={role === "owner"} /> : section === "automation" ? <Automation guild={guild} owner={role === "owner"} /> : <SettingsPanel guild={guild} owner={role === "owner"} />}</main></div>;
}
