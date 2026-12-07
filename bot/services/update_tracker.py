from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord

from bot.database.models import UpdateProgressRecord
from bot.services.gemini_service import GeminiError, clamp
from bot.utils.discord_io import Problem
from bot.utils.time_parser import parse_duration

if TYPE_CHECKING:
    from bot.utils.gemini_pool import GeminiKeyClient, GeminiKeyPool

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


def build_manual_release(version: str, notes: str, impact: str = "") -> ReleaseDraft:
    title = clamp(version.strip(), 180) if version.strip() else "🌙 Cập nhật Moonys"
    parts = [notes.strip()] if notes.strip() else []
    if impact.strip():
        parts.append(f"**📌 Ảnh hưởng & Ghi chú**\n{impact.strip()}")
    return ReleaseDraft(title, clamp("\n\n".join(parts), 2600), [], [], [], "")


async def generate_release_changelog(
    pool: GeminiKeyPool,
    *,
    raw_changes: str,
    version_title: str = "",
    notes: str = "",
    primary_model: str | None = None,
    fallback_model: str | None = None,
) -> ReleaseDraft:
    if pool.total_keys == 0 and not pool.has_available_keys:
        raise GeminiError("ask.missing")
    prompt = (
        "Bạn là biên tập viên bản phát hành Moonys BOT. Dựa hoàn toàn trên dữ kiện bên dưới "
        "(không tự bịa tính năng hay số liệu), hãy biên tập thông báo cập nhật tiếng Việt súc tích "
        "và trả về ĐÚNG một JSON object duy nhất gồm các khóa: "
        "release_name, tagline, new_features (mảng chuỗi), improvements (mảng chuỗi), "
        "bug_fixes (mảng chuỗi), footer_note.\n"
        f"Tiêu đề/phiên bản gợi ý: {version_title[:180] or '(tự đặt tiêu đề ngắn gọn có emoji 🌙)'}\n"
        f"Danh sách thay đổi:\n{raw_changes[:3500]}\n"
        f"Ghi chú & ảnh hưởng:\n{notes[:1000]}"
    )
    contents = [{"role": "user", "parts": [{"text": prompt}]}]
    gen_cfg: dict[str, Any] = {
        "responseMimeType": "application/json",
        "maxOutputTokens": 4096,
    }

    async def _invoke(client: GeminiKeyClient, active_model: str) -> str:
        data = await client.generate_content(
            active_model,
            contents=contents,
            generation_config=gen_cfg,
            timeout=25.0,
        )
        candidates = data.get("candidates") or []
        if not candidates:
            if data.get("promptFeedback", {}).get("blockReason"):
                raise GeminiError("ask.blocked")
            raise GeminiError("ask.empty_response")
        parts = candidates[0].get("content", {}).get("parts", [])
        raw = "".join(str(p.get("text", "")) for p in parts if not p.get("thought"))
        if not raw.strip():
            raise GeminiError("ask.empty_response")
        return raw

    raw_json = await pool.execute(
        _invoke,
        primary_model=primary_model,
        fallback_model=fallback_model,
    )
    return parse_release_draft(raw_json, version_title)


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
