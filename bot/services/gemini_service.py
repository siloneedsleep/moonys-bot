from __future__ import annotations

from urllib.parse import quote

import aiohttp

QUESTION_LIMIT = 2000
ANSWER_LIMIT = 2600
SYSTEM = "Bạn là Moonys BOT. Trả lời rõ ràng, hữu ích, chính xác và ngắn gọn bằng tiếng Việt. Không tiết lộ khóa hoặc token."


class GeminiError(Exception):
    def __init__(self, key: str):
        self.key = key
        super().__init__(key)


def clamp(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


async def generate(key: str | None, model: str, question: str, history: list[tuple[str, str]]) -> str:
    if not key:
        raise GeminiError("ask.missing")
    contents = []
    for q, a in history[-3:]:
        contents.extend([{"role": "user", "parts": [{"text": clamp(q, 800)}]},
                         {"role": "model", "parts": [{"text": clamp(a, 1000)}]}])
    contents.append({"role": "user", "parts": [{"text": clamp(question, QUESTION_LIMIT)}]})
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{quote(model, safe='-._')}:generateContent"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as session:  # noqa: SIM117
            async with session.post(url, headers={"x-goog-api-key": key}, json={
                "systemInstruction": {"parts": [{"text": SYSTEM}]}, "contents": contents,
                "generationConfig": {"maxOutputTokens": 2048},
            }) as response:
                if response.status == 429:
                    raise GeminiError("ask.quota")
                if response.status != 200:
                    raise GeminiError("ask.failed")
                data = await response.json()
        parts = data["candidates"][0]["content"]["parts"]
        answer = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if not answer.strip():
            raise GeminiError("ask.failed")
        return clamp(answer, ANSWER_LIMIT)
    except TimeoutError as exc:
        raise GeminiError("ask.timeout") from exc
    except (aiohttp.ClientError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise GeminiError("ask.failed") from exc
