from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord

from bot.database.models import UpdateProgressRecord
from bot.services.gemini_service import clamp
from bot.services.status_update import generate_status_text
from bot.utils.discord_io import Problem
from bot.utils.time_parser import parse_duration

if TYPE_CHECKING:
    from bot.utils.gemini_pool import GeminiKeyPool

MAX_UPDATE_SECONDS = 7 * 86400
_DURATION = re.compile(r"(?:\d+\s*[smhd]\s*)+", re.IGNORECASE)


def parse_update_duration(raw: str, *, maximum: int = MAX_UPDATE_SECONDS) -> int:
    text = raw.strip()
    if len(text) > 100 or not _DURATION.fullmatch(text):
        raise ValueError("Thời gian không hợp lệ. Dùng 45s, 15m, 1h30m hoặc 1d.")
    try:
        return parse_duration(text, min_seconds=15, max_seconds=maximum)
    except (Problem, ValueError, OverflowError) as exc:
        raise ValueError(f"Thời gian phải từ 15 giây đến {maximum // 86400} ngày.") from exc


@dataclass(slots=True)
class ReleaseDraft:
    release_name: str
    tagline: str
    new_features: list[str]
    improvements: list[str]
    bug_fixes: list[str]
    footer_note: str

    def body(self) -> str:
        parts = [self.tagline] if self.tagline else []
        for heading, values in (
            ("✨ Tính năng mới", self.new_features),
            ("⚡ Tối ưu & Nâng cấp", self.improvements),
            ("🛠️ Sửa lỗi", self.bug_fixes),
        ):
            if values:
                parts.append("**" + heading + "**\n" + "\n".join(f"• {value}" for value in values))
        if self.footer_note:
            parts.append(self.footer_note)
        return clamp(discord.utils.escape_mentions("\n\n".join(parts)), 2600)


def parse_release_draft(raw: str, version: str = "") -> ReleaseDraft:
    text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", raw.strip(), flags=re.IGNORECASE)
    default_title = f"🌙 Moonys {version.strip()}" if version.strip() else "🌙 Cập nhật Moonys"
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise TypeError("invalid response")
        def strings(key: str) -> list[str]:
            value = data.get(key)
            if not isinstance(value, list):
                return []
            return [clamp(str(item), 200) for item in value[:10] if isinstance(item, str) and item.strip()]
        draft = ReleaseDraft(
            clamp(str(data.get("release_name") or default_title), 180),
            clamp(str(data.get("tagline") or ""), 250),
            strings("new_features"), strings("improvements"), strings("bug_fixes"),
            clamp(str(data.get("footer_note") or ""), 200),
        )
        if not any((draft.tagline, draft.new_features, draft.improvements, draft.bug_fixes, draft.footer_note)):
            raise ValueError("empty response")
        return draft
    except (TypeError, ValueError, json.JSONDecodeError):
        lines = [line.strip(" •-\t") for line in text.splitlines() if line.strip()]
        return ReleaseDraft(clamp(default_title, 180), "", [], [clamp(line, 200) for line in lines[:10]], [], "")


async def generate_release(
    key: str | None,
    model: str,
    version: str,
    notes: str,
    impact: str,
    *,
    pool: GeminiKeyPool | None = None,
    fallback_model: str | None = None,
) -> ReleaseDraft:
    prompt = (
        "Bạn là biên tập viên Moonys BOT. Chỉ dùng dữ kiện trong ghi chú, không bịa tính năng hay tác động. "
        "Viết tiếng Việt rõ ràng, ngắn gọn; nếu thiếu tên phiên bản, có thể tạo codename Moonys. "
        "Trả đúng JSON với release_name, tagline, new_features, improvements, bug_fixes, footer_note; "
        "ba mục giữa là danh sách chuỗi. Không thêm @everyone hay đề cập người dùng.\n"
        f"Gợi ý tên: {version[:180]}\nThay đổi: {notes[:3000]}\nẢnh hưởng: {impact[:1000]}"
    )
    if pool is not None or fallback_model is not None:
        raw = await generate_status_text(
            key, model, prompt, pool=pool, fallback_model=fallback_model
        )
    else:
        raw = await generate_status_text(key, model, prompt)
    return parse_release_draft(raw, version)


def progress_percent(record: UpdateProgressRecord, now: float) -> int:
    if record.status == "completed":
        return 100
    point = record.stopped_at if record.status == "cancelled" and record.stopped_at is not None else now
    return max(0, min(100, int((point - record.started_at) * 100 / max(1.0, record.end_at - record.started_at))))


def progress_interval(duration: float) -> int:
    return 4 if duration <= 60 else 12 if duration <= 900 else 45 if duration <= 7200 else 180


def render_update_progress_block(record: UpdateProgressRecord, now: float) -> str:
    percent = progress_percent(record, now)
    filled = percent * 20 // 100
    bar = "▰" * 20 if percent == 100 else "▰" * filled + "◈" + "▱" * (19 - filled)
    if record.status == "cancelled":
        phase = "🔴 Tiến trình đã được hủy"
    elif percent == 100:
        phase = "✅ Bản cập nhật đã hoàn tất!"
    elif percent < 20:
        phase = "📦 Khởi tạo & Sao lưu hệ thống"
    elif percent < 50:
        phase = "⚙️ Triển khai tính năng mới"
    elif percent < 80:
        phase = "⚡ Tối ưu hiệu năng & Đồng bộ lệnh"
    else:
        phase = "🧪 Kiểm thử ổn định & Hoàn tất"
    return (
        f"{bar}  **{percent}%**\n{phase}\n"
        f"-# Bắt đầu: <t:{int(record.started_at)}:t> • Dự kiến xong: <t:{int(record.end_at)}:R>\n"
        "-# Tiến trình ước tính theo thời gian, không tự chạy tác vụ hệ thống."
    )
