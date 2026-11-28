from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

import discord

from bot.database.models import ConfessionConfig

INVITE = re.compile(r"(?:discord(?:app)?\.com/invite|discord\.gg)/[a-z0-9-]+", re.IGNORECASE)
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
IMAGE_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})


def compute_author_hash(guild_id: int, user_id: int) -> str:
    digest = hashlib.sha256(f"{guild_id}:{user_id}:moonys_cfs".encode()).hexdigest()
    return "#" + digest[:4].upper()


def sanitize_confession_text(text: str, limit: int = 2000) -> str:
    value = re.sub(r"\n[\t ]*\n(?:[\t ]*\n)+", "\n\n", text.strip())
    value = re.sub(r"@(everyone|here)\b", "@\u200b\\1", value, flags=re.IGNORECASE)
    value = re.sub(r"<@([!&]?)(\d+)>", lambda match: f"<@\u200b{match[1]}{match[2]}>", value)
    return value[:limit]


def redact_user_ids(text: str, *user_ids: int) -> str:
    for user_id in user_ids:
        if user_id:
            text = text.replace(str(user_id), "[đã ẩn]")
    return text


def valid_image_url(value: str) -> bool:
    if len(value) > 2048 or any(c.isspace() for c in value):
        return False
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        return bool(parsed.scheme.lower() in ("http", "https") and host and not parsed.username and not parsed.password
                    and (host in IMAGE_HOSTS or parsed.path.lower().endswith(IMAGE_EXTENSIONS)))
    except ValueError:
        return False


def validate_confession_submission(text: str, image_url: str | None, cfg: ConfessionConfig,
                                   member: discord.Member, *, now: datetime | None = None,
                                   min_length: int = 10, max_length: int = 2000) -> tuple[bool, str | None]:
    if not cfg.enabled:
        return False, "Hệ thống confession đang tắt."
    if member.bot or member.id in cfg.banned_user_ids:
        return False, "Bạn không thể gửi confession."
    if not min_length <= len(text.strip()) <= max_length:
        return False, f"Nội dung cần từ {min_length} đến {max_length} ký tự."
    normalized = re.sub(r"[\u200b-\u200d\ufeff]", "", text).casefold()
    if INVITE.search(normalized):
        return False, "Không được gửi liên kết mời Discord."
    if any(word.strip().casefold() in normalized for word in cfg.blocked_words if word.strip()):
        return False, "Nội dung chứa từ bị chặn."
    if ((now or datetime.now(UTC)) - member.created_at).total_seconds() < max(0, cfg.min_account_days) * 86400:
        return False, "Tài khoản chưa đủ tuổi để gửi confession."
    if image_url and (not cfg.allow_images or not valid_image_url(image_url) or str(member.id) in image_url):
        return False, "Đường dẫn ảnh không hợp lệ hoặc ảnh đang bị tắt."
    return True, None
