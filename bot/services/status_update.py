from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import aiohttp
import discord

from bot.services.gemini_service import GeminiError, clamp
from bot.ui.v2_factory import V2Palette
from bot.utils.gemini_pool import GeminiKeyClient, GeminiKeyPool

PLACEHOLDER = "{{NOTIFY_ROLE}}"


@dataclass(slots=True)
class Announcement:
    title: str
    subtitle: str
    body: str
    ping_placement: str
    footer: str
    color: int = int(V2Palette.BRAND)
    banner: str = ""


def parse_announcement(raw: str) -> Announcement:
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise TypeError
        title = str(data.get("title") or "🚀 CẬP NHẬT MOONYS BOT")
        body = str(data.get("body") or "")
        if not body.strip():
            raise ValueError
        subtitle = str(data.get("subtitle") or "")
        footer = str(data.get("footer") or "Moonys Community")
        placement = str(data.get("ping_placement") or "bottom")
    except (ValueError, TypeError):
        title, subtitle, body, placement, footer = "🚀 CẬP NHẬT MOONYS BOT", "", text, "bottom", "Moonys Community"
    return Announcement(clamp(title, 200), clamp(subtitle, 300), clamp(body, 2700),
                        placement if placement in {"top", "after_intro", "bottom"} else "bottom", clamp(footer, 150))


def role_text(draft: Announcement, role_id: int | None) -> str:
    mention = f"<@&{role_id}>" if role_id else ""
    body = draft.body
    if PLACEHOLDER in body:
        first, *remaining = body.split(PLACEHOLDER)
        return first + mention + "".join(remaining)
    if not mention:
        return body
    if draft.ping_placement == "top":
        return mention + "\n\n" + body
    if draft.ping_placement == "after_intro":
        intro, separator, rest = body.partition("\n")
        return intro + "\n\n" + mention + (separator + rest if separator else "")
    return body + "\n\n" + mention


def detect_notification_role(roles: Sequence[discord.Role]) -> discord.Role | None:
    terms = ("thong bao bot", "bot update", "update", "thong bao", "notify", "announcement")
    for term in terms:
        for role in roles:
            name = "".join(c for c in unicodedata.normalize("NFKD", role.name.lower()) if not unicodedata.combining(c)).replace("đ", "d")
            if term in name and not role.is_default() and not role.managed:
                return role
    return None


async def git_summary() -> str:
    try:
        process = await asyncio.create_subprocess_exec("git", "log", "-n", "8", "--pretty=format:%s",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=5)
        except TimeoutError:
            process.kill()
            await process.wait()
            return ""
        return output.decode("utf-8", errors="replace")[:6000] if process.returncode == 0 else ""
    except (OSError, NotImplementedError):
        return ""


async def generate_status(
    key: str | None,
    model: str,
    notes: str,
    instruction: str = "",
    *,
    pool: GeminiKeyPool | None = None,
    fallback_model: str | None = None,
) -> Announcement:
    if not key and (pool is None or pool.total_keys == 0):
        raise GeminiError("ask.missing")
    prompt = (
        "Bạn là biên tập viên Moonys BOT. Chỉ dùng dữ kiện được cung cấp; không tự bịa tính năng, ngày hay phiên bản. "
        "Viết tiếng Việt chuyên nghiệp, ngắn gọn. Trả JSON gồm title, subtitle, body, footer, ping_placement "
        "(top, after_intro hoặc bottom). Có thể đặt {{NOTIFY_ROLE}} trong body. "
        f"Ghi chú:\n{notes[:6000]}\nChỉ dẫn bổ sung:\n{instruction[:500]}"
    )
    if pool is not None or fallback_model is not None:
        raw = await generate_status_text(
            key, model, prompt, pool=pool, fallback_model=fallback_model
        )
    else:
        raw = await generate_status_text(key, model, prompt)
    return parse_announcement(raw)


async def generate_status_text(
    key: str | None,
    model: str,
    prompt: str,
    *,
    pool: GeminiKeyPool | None = None,
    fallback_model: str | None = None,
) -> str:
    """Shared non-blocking Gemini request for structured announcement drafts."""
    contents = [{"role": "user", "parts": [{"text": prompt[:8000]}]}]
    gen_cfg: dict[str, Any] = {
        "responseMimeType": "application/json",
        "maxOutputTokens": 8192,
    }

    if pool is not None:
        if pool.total_keys == 0 and not key:
            raise GeminiError("ask.missing")

        async def _invoke(client: GeminiKeyClient, active_model: str) -> str:
            data = await client.generate_content(
                active_model,
                contents=contents,
                generation_config=gen_cfg,
                timeout=30.0,
            )
            candidates = data.get("candidates") or []
            if not candidates:
                raise GeminiError("ask.empty_response")
            parts = candidates[0].get("content", {}).get("parts", [])
            raw = "".join(str(p.get("text", "")) for p in parts if not p.get("thought"))
            if not raw.strip():
                raise GeminiError("ask.empty_response")
            return raw

        return await pool.execute(
            _invoke,
            model=model,
            fallback_model=fallback_model,
        )

    if not key:
        raise GeminiError("ask.missing")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{quote(model, safe='-._')}:generateContent"
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session,
            session.post(
                url,
                headers={"x-goog-api-key": key},
                json={"contents": contents, "generationConfig": gen_cfg},
            ) as response,
        ):
            if response.status == 429:
                raise GeminiError("ask.quota")
            if response.status in (401, 403):
                raise GeminiError("ask.credentials")
            if response.status == 404:
                raise GeminiError("ask.model_unavailable")
            if response.status != 200:
                raise GeminiError("ask.failed")
            data_raw: Any = await response.json()
        parts_raw = data_raw["candidates"][0]["content"]["parts"]
        raw_out = "".join(p.get("text", "") for p in parts_raw if not p.get("thought"))
        if not raw_out.strip():
            raise GeminiError("ask.empty_response")
        return raw_out
    except TimeoutError as exc:
        raise GeminiError("ask.timeout") from exc
    except (aiohttp.ClientError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise GeminiError("ask.failed") from exc
