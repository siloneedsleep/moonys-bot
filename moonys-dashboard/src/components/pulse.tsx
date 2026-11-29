"use client";

import { ArrowUpRight, Heart, MessageCircle, RefreshCw, Sparkles } from "lucide-react";
import Link from "next/link";
import { discordMessageLink, epochSeconds, updatePercent } from "../lib/pulse";
import { Badge, Empty, formatNumber, formatTime, label, Loading, Notice, obj, rows, useData, type Row } from "./ui";

function OpenInDiscord({ guild, channel, message }: { guild: string; channel: unknown; message: unknown }) {
  const href = discordMessageLink(guild, channel, message);
  return href ? <a className="pulse-discord" href={href} target="_blank" rel="noopener noreferrer">Xem trên Discord <ArrowUpRight size={13} aria-hidden="true" /></a> : null;
}

export function Pulse({ guild }: { guild: string }) {
  const state = useData(guild ? `pulse?guild=${encodeURIComponent(guild)}` : null);
  return <PulseSnapshot guild={guild} {...state} />;
}

export function PulseSnapshot({ guild, data, loading, error, refresh }: { guild: string; data: Row; loading: boolean; error: string; refresh: () => void }) {
  const booster = obj(data.booster), level = obj(data.leveling);
  const observed = epochSeconds(data.observedAt);
  const updates = rows(data.updates), polls = rows(data.polls);
  return <section className="pulse-panel" aria-labelledby="pulse-title">
    <div className="pulse-heading">
      <div><p className="eyebrow">✦ MỘT CHÚT NHỊP SỐNG CỦA SERVER</p><h2 id="pulse-title">Moonys Pulse</h2><p className="muted">Những điều cộng đồng đang cùng nhau tạo nên.</p></div>
      <div className="pulse-actions"><span aria-live="polite">{observed ? `Cập nhật ${formatTime(observed)}` : "Dữ liệu từ Moonys"}</span><button type="button" className="outline pulse-refresh" onClick={refresh} disabled={loading}><RefreshCw size={14} aria-hidden="true" /> Làm mới</button></div>
    </div>
    {loading ? <Loading /> : error ? <Notice message={error} error /> : <>
      <div className="pulse-systems">
        <article className="pulse-system"><span className="pulse-icon pink"><Heart size={18} aria-hidden="true" /></span><div className="pulse-system-body"><div className="pulse-system-title"><strong>Booster</strong><Badge tone={booster.enabled ? "good" : "neutral"}>{booster.enabled ? "Đang bật" : booster.configured ? "Đang tắt" : "Chưa thiết lập"}</Badge></div><p>{booster.channelId ? "Đã chọn kênh cảm ơn" : "Chưa chọn kênh cảm ơn"}</p></div><Link href="/config?tab=booster" className="pulse-config" aria-label="Mở cấu hình booster">Cấu hình <ArrowUpRight size={13} aria-hidden="true" /></Link></article>
        <article className="pulse-system"><span className="pulse-icon lavender"><Sparkles size={18} aria-hidden="true" /></span><div className="pulse-system-body"><div className="pulse-system-title"><strong>Cấp độ</strong><Badge tone={level.enabled ? "good" : "neutral"}>{level.enabled ? "Đang bật" : "Đang tắt"}</Badge></div><p>{formatNumber(level.members)} hồ sơ · Chat {level.enabled && level.chat ? "bật" : "tắt"} · Voice {level.enabled && level.voice ? "bật" : "tắt"}</p></div><Link href="/config?tab=leveling" className="pulse-config" aria-label="Mở cấu hình cấp độ">Cấu hình <ArrowUpRight size={13} aria-hidden="true" /></Link></article>
      </div>
      <div className="pulse-activity">
        <section className="pulse-column" aria-labelledby="pulse-updates"><div className="pulse-column-heading"><span className="pulse-icon small lavender"><Sparkles size={16} aria-hidden="true" /></span><div><h3 id="pulse-updates">Đang cập nhật</h3><p>Tiến trình ước tính theo thời gian</p></div></div>
          {updates.length ? <div className="pulse-list">{updates.map((item, index) => {
            const percent = updatePercent(item.startAt, item.endAt, observed ?? 0);
            return <article className="pulse-entry" key={label(item.id, String(index))}><div className="pulse-entry-top"><strong>{label(item.name, "Cập nhật Moonys")}</strong><span>{percent === null ? "—" : `${percent}%`}</span></div>{percent !== null && <progress className="pulse-progress" value={percent} max={100} aria-label={`Tiến trình ${label(item.name, "cập nhật")}`} />}<div className="pulse-entry-foot"><span>{epochSeconds(item.endAt) ? `Dự kiến ${formatTime(item.endAt)}` : "Chưa có thời gian kết thúc"}</span><OpenInDiscord guild={guild} channel={item.channelId} message={item.messageId} /></div></article>;
          })}</div> : <Empty>Chưa có bản cập nhật nào đang diễn ra.</Empty>}
        </section>
        <section className="pulse-column" aria-labelledby="pulse-polls"><div className="pulse-column-heading"><span className="pulse-icon small pink"><MessageCircle size={16} aria-hidden="true" /></span><div><h3 id="pulse-polls">Bình chọn đang mở</h3><p>Chỉ hiển thị tổng số người tham gia</p></div></div>
          {polls.length ? <div className="pulse-list">{polls.map((item, index) => {
            const end = epochSeconds(item.endAt);
            const timing = end === null ? "Không giới hạn thời gian" : observed && end <= observed ? "Đang chờ bot kết thúc" : `Kết thúc ${formatTime(end)}`;
            return <article className="pulse-entry" key={label(item.id, String(index))}><div className="pulse-entry-top"><strong>{label(item.question, "Bình chọn")}</strong>{item.anonymous === true && <Badge>Ẩn danh</Badge>}</div><p className="pulse-participants">{formatNumber(item.participants)} người tham gia</p><div className="pulse-entry-foot"><span>{timing}</span><OpenInDiscord guild={guild} channel={item.channelId} message={item.messageId} /></div></article>;
          })}</div> : <Empty>Chưa có bình chọn nào đang mở.</Empty>}
        </section>
      </div>
    </>}
  </section>;
}
