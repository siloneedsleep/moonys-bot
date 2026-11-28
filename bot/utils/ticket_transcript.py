from __future__ import annotations

import html
import io
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import discord

from bot.database.models import TicketRecord

LIMIT = 7_500_000
LOCAL = timezone(timedelta(hours=7))


def escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def safe_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 2048 or any(c.isspace() for c in value):
        return ""
    try:
        parsed = urlparse(value)
        return value if parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username and not parsed.password else ""
    except ValueError:
        return ""


def local_time(timestamp: float | None) -> str:
    return datetime.fromtimestamp(timestamp, LOCAL).strftime("%d/%m/%Y %H:%M:%S UTC+7") if timestamp else "—"


def format_content(content: str) -> str:
    parts = re.split(r"(```[\s\S]*?```|`[^`\n]+`)", content)
    rendered = []
    for part in parts:
        if part.startswith("```") and part.endswith("```"):
            rendered.append("<pre><code>" + escape(part[3:-3]) + "</code></pre>")
        elif part.startswith("`") and part.endswith("`"):
            rendered.append("<code>" + escape(part[1:-1]) + "</code>")
        else:
            text = escape(part)
            text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
            text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", text)
            rendered.append(text)
    return "".join(rendered)


def component_texts(components: list[Any]) -> list[str]:
    output: list[str] = []
    def visit(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == 10 and isinstance(node.get("content"), str):
                output.append(node["content"])
            for child in node.get("components", []):
                visit(child)
        elif hasattr(node, "to_dict"):
            visit(node.to_dict())
    for component in components:
        visit(component)
    return output


def render_message(message: discord.Message, staff_role_ids: set[int]) -> str:
    author = message.author
    name = escape(author.display_name)
    avatar = safe_url(getattr(getattr(author, "display_avatar", None), "url", ""))
    avatar_html = f'<img class="avatar" src="{escape(avatar)}" alt="">' if avatar else '<span class="avatar fallback">●</span>'
    roles = getattr(author, "roles", ())
    badge = ' <b class="badge">BOT</b>' if author.bot else ' <b class="badge">STAFF</b>' if any(role.id in staff_role_ids for role in roles) else ""
    created = message.created_at.timestamp()
    parts = [format_content(message.clean_content)] if message.clean_content else []
    for embed in message.embeds:
        parts.extend(escape(value) for value in (embed.title, embed.description) if value)
        for field in embed.fields:
            parts.append(f"<strong>{escape(field.name)}</strong>\n{escape(field.value)}")
    parts.extend(escape(text) for text in component_texts(list(message.components)))
    for attachment in message.attachments:
        url = safe_url(attachment.url)
        if not url:
            continue
        href = escape(url)
        filename = escape(attachment.filename)
        if (attachment.content_type or "").startswith("image/"):
            parts.append(f'<a href="{href}" rel="noreferrer"><img class="attachment" src="{href}" alt="{filename}"></a>')
        else:
            parts.append(f'<a href="{href}" rel="noreferrer">📎 {filename}</a>')
    return f'<article>{avatar_html}<div><header><strong>{name}</strong>{badge} <small>{escape(local_time(created))}</small></header><div class="content">' + "\n".join(parts) + "</div></div></article>"


async def build_ticket_transcript(channel: discord.TextChannel, ticket: TicketRecord, *, staff_role_ids: set[int] | None = None) -> tuple[discord.File, int]:
    guild = channel.guild
    opener = guild.get_member(ticket.opener_id)
    claimed = guild.get_member(ticket.claimed_by_id) if ticket.claimed_by_id else None
    head = f"""<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src https: http:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><title>Ticket #{ticket.ticket_number:04d}</title><style>
body{{background:#313338;color:#dbdee1;font:15px system-ui;margin:0}}main{{max-width:960px;margin:auto;padding:24px}}.heading,article{{background:#2b2d31;border-radius:8px;padding:16px;margin:10px 0}}h1{{color:#c8b6ff}}article{{display:flex;gap:14px}}.avatar{{width:40px;height:40px;border-radius:50%}}.fallback{{background:#5865f2}}small{{color:#b5bac1}}.badge{{background:#5865f2;font-size:10px;padding:2px 4px;border-radius:4px}}.content{{white-space:pre-wrap;overflow-wrap:anywhere}}.attachment{{max-width:100%;max-height:400px}}a{{color:#a8d8ff}}
</style></head><body><main><div class="heading"><h1>🎫 Ticket #{ticket.ticket_number:04d} • {escape(guild.name)}</h1><p>Danh mục: {escape(ticket.category_key)} • Trạng thái: {escape(ticket.status)}</p><p>Người mở: {escape(opener.display_name if opener else ticket.opener_id)} ({ticket.opener_id}) • Staff: {escape(claimed.display_name if claimed else ticket.claimed_by_id or '—')}</p><p>Mở: {escape(local_time(ticket.created_at))} • Đóng: {escape(local_time(ticket.closed_at))}</p><p>Lý do: {escape(ticket.close_reason or '—')}</p><p>__MESSAGE_COUNT__</p></div>"""
    tail = "</main></body></html>"
    chunks: list[str] = []
    size = len(head.encode("utf-8")) + len(tail.encode("utf-8")) + 256
    count = 0
    async for message in channel.history(limit=1000, oldest_first=True):
        rendered = render_message(message, staff_role_ids or set())
        byte_count = len(rendered.encode("utf-8"))
        if size + byte_count > LIMIT:
            chunks.append('<p>Transcript đã được rút gọn do giới hạn kích thước.</p>')
            break
        chunks.append(rendered)
        size += byte_count
        count += 1
    document = head.replace("__MESSAGE_COUNT__", f"Số tin nhắn hiển thị: {count}") + "".join(chunks) + tail
    return discord.File(io.BytesIO(document.encode("utf-8")), filename=f"ticket-{ticket.ticket_number:04d}-{ticket.ticket_id}.html"), count
