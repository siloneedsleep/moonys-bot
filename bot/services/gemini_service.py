from __future__ import annotations

import logging
from typing import Any, Self
from urllib.parse import quote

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
    def __init__(self, key: str):
        self.key = key
        super().__init__(key)


def clamp(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


async def generate(
    key: str | None,
    model: str,
    question: str,
    history: list[tuple[str, str]],
    *,
    pool: Any = None,
) -> str:
    if pool is None and not key:
        raise GeminiError("ask.missing")
    if pool is not None and getattr(pool, "total_keys", 0) == 0 and not key:
        raise GeminiError("ask.missing")
    contents = []
    for q, a in history[-3:]:
        contents.extend(
            [
                {"role": "user", "parts": [{"text": clamp(q, 800)}]},
                {"role": "model", "parts": [{"text": clamp(a, 1000)}]},
            ]
        )
    contents.append(
        {"role": "user", "parts": [{"text": clamp(question, QUESTION_LIMIT)}]}
    )
    if pool is not None:
        used_model = model

        async def _invoke_pool(client: Any, active_model: str) -> str:
            nonlocal used_model
            used_model = active_model
            data = await client.generate_content(
                active_model,
                contents=contents,
                system_instruction=SYSTEM,
                generation_config={"maxOutputTokens": 8192},
                timeout=25.0,
            )
            candidates = data.get("candidates") or []
            if not candidates:
                if data.get("promptFeedback", {}).get("blockReason"):
                    raise GeminiError("ask.blocked")
                raise GeminiError("ask.empty_response")
            first = candidates[0]
            parts = first.get("content", {}).get("parts", [])
            answer = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            if not answer.strip():
                reason = first.get("finishReason", "UNKNOWN")
                if reason in {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT"}:
                    raise GeminiError("ask.blocked")
                raise GeminiError("ask.empty_response")
            return answer

        fallback = DEFAULT_GEMINI_MODEL if model != DEFAULT_GEMINI_MODEL else None
        reply_text: str = await pool.execute(
            _invoke_pool, model=model, fallback_model=fallback
        )
        return GeminiReply(clamp(reply_text, ANSWER_LIMIT), used_model)
    if not key:
        raise GeminiError("ask.missing")
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=25)
        ) as session:
            models = [model, DEFAULT_GEMINI_MODEL] if model == LEGACY_MODEL else [model]
            for candidate in models:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{quote(candidate, safe='-._')}:generateContent"
                async with session.post(
                    url,
                    headers={"x-goog-api-key": key},
                    json={
                        "systemInstruction": {"parts": [{"text": SYSTEM}]},
                        "contents": contents,
                        "generationConfig": {"maxOutputTokens": 8192},
                    },
                ) as response:
                    if response.status == 404 and candidate == LEGACY_MODEL:
                        log.warning(
                            "Gemini model is unavailable (HTTP 404); trying the current default model"
                        )
                        continue
                    if response.status == 429:
                        raise GeminiError("ask.quota")
                    if response.status in (400, 401, 403):
                        log.warning(
                            "Gemini request rejected (HTTP %s)", response.status
                        )
                        reason = ""
                        if response.status == 400:
                            try:
                                error_data = await response.json()
                                details = error_data.get("error", {}).get("details", [])
                                reason = next(
                                    (
                                        item.get("reason", "")
                                        for item in details
                                        if item.get("reason") == "API_KEY_INVALID"
                                    ),
                                    "",
                                )
                            except (
                                aiohttp.ClientError,
                                ValueError,
                                TypeError,
                                AttributeError,
                            ):
                                pass
                        raise GeminiError(
                            "ask.credentials"
                            if response.status in (401, 403)
                            or reason == "API_KEY_INVALID"
                            else "ask.bad_request"
                        )
                    if response.status == 404:
                        raise GeminiError("ask.model_unavailable")
                    if response.status != 200:
                        log.warning("Gemini request failed (HTTP %s)", response.status)
                        raise GeminiError("ask.failed")
                    data = await response.json()
                    break
            else:
                raise GeminiError("ask.model_unavailable")
        candidates = data.get("candidates") or []
        if not candidates:
            if data.get("promptFeedback", {}).get("blockReason"):
                raise GeminiError("ask.blocked")
            log.warning("Gemini returned no candidates")
            raise GeminiError("ask.empty_response")
        first = candidates[0]
        parts = first.get("content", {}).get("parts", [])
        answer = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if not answer.strip():
            reason = first.get("finishReason", "UNKNOWN")
            if reason in {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT"}:
                raise GeminiError("ask.blocked")
            log.warning(
                "Gemini returned no text (finish reason: %s)",
                reason if reason in {"STOP", "MAX_TOKENS", "OTHER"} else "UNKNOWN",
            )
            raise GeminiError("ask.empty_response")
        return GeminiReply(clamp(answer, ANSWER_LIMIT), candidate)
    except TimeoutError as exc:
        raise GeminiError("ask.timeout") from exc
    except (
        aiohttp.ClientError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
    ) as exc:
        log.warning(
            "Gemini request failed due to a transport or response format error (%s)",
            type(exc).__name__,
        )
        raise GeminiError("ask.failed") from exc
