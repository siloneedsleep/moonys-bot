from __future__ import annotations

import logging
from typing import Any, Self

import aiohttp

from bot.config import DEFAULT_GEMINI_MODEL

log = logging.getLogger(__name__)
QUESTION_LIMIT = 2000
ANSWER_LIMIT = 2600
SYSTEM = "Bạn là Moonys BOT. Trả lời rõ ràng, hữu ích, chính xác và ngắn gọn bằng tiếng Việt. Không tiết lộ khóa hoặc token."
LEGACY_MODEL = "gemini-2.5-flash"


class GeminiReply(str):
    model: str

    def __new__(cls, text: str, model: str) -> Self:
        obj = super().__new__(cls, text)
        obj.model = model
        return obj


class GeminiError(Exception):
    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(key)


def clamp(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _extract_answer_from_payload(data: dict[str, Any]) -> str:
    candidates = data.get("candidates") or []
    if not candidates:
        if data.get("promptFeedback", {}).get("blockReason"):
            raise GeminiError("ask.blocked")
        log.warning("Gemini returned no candidates")
        raise GeminiError("ask.empty_response")
    first = candidates[0]
    parts = first.get("content", {}).get("parts", [])
    answer = "".join(str(p.get("text", "")) for p in parts if not p.get("thought"))
    if not answer.strip():
        reason = str(first.get("finishReason", "UNKNOWN"))
        if reason in {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT"}:
            raise GeminiError("ask.blocked")
        log.warning(
            "Gemini returned no text (finish reason: %s)",
            reason if reason in {"STOP", "MAX_TOKENS", "OTHER"} else "UNKNOWN",
        )
        raise GeminiError("ask.empty_response")
    return answer


async def generate(
    key: str | None,
    model: str,
    question: str,
    history: list[tuple[str, str]],
    *,
    pool: Any = None,
    fallback_model: str | None = None,
    image_parts: list[dict[str, Any]] | None = None,
    system_instruction: str | None = None,
) -> str:
    from bot.utils.gemini_pool import GeminiKeyPool

    active_pool = pool
    use_ephemeral = active_pool is None
    if active_pool is None:
        clean_key = (key or "").strip()
        if not clean_key:
            raise GeminiError("ask.missing")
        active_pool = GeminiKeyPool(
            keys_file=None,
            env_api_key=clean_key,
            use_default_fallbacks=False,
            session_factory=aiohttp.ClientSession,
        )
    elif active_pool.total_keys == 0 and not active_pool.has_available_keys:
        raise GeminiError("ask.missing")

    contents: list[dict[str, Any]] = []
    for q, a in history[-3:]:
        contents.extend(
            [
                {"role": "user", "parts": [{"text": clamp(q, 800)}]},
                {"role": "model", "parts": [{"text": clamp(a, 1000)}]},
            ]
        )
    user_parts: list[dict[str, Any]] = []
    if image_parts:
        user_parts.extend(image_parts)
    user_parts.append({"text": clamp(question, QUESTION_LIMIT)})
    contents.append({"role": "user", "parts": user_parts})

    used_model = model
    active_system = (system_instruction or "").strip() or SYSTEM

    async def _invoke_pool(client: Any, active_model: str) -> str:
        nonlocal used_model
        used_model = active_model
        data = await client.generate_content(
            active_model,
            contents=contents,
            system_instruction=active_system,
            generation_config={"maxOutputTokens": 8192},
            timeout=25.0,
        )
        return _extract_answer_from_payload(data)

    if use_ephemeral:
        resolved_fallback = (
            DEFAULT_GEMINI_MODEL if model == LEGACY_MODEL else fallback_model
        )
    else:
        resolved_fallback = (
            fallback_model
            if fallback_model is not None
            else (DEFAULT_GEMINI_MODEL if model != DEFAULT_GEMINI_MODEL else None)
        )

    reply_text: str = await active_pool.execute(
        _invoke_pool,
        primary_model=model,
        fallback_model=resolved_fallback,
    )
    return GeminiReply(clamp(reply_text, ANSWER_LIMIT), used_model)
