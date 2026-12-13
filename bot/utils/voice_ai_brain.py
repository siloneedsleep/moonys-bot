from __future__ import annotations

import base64
import json
import logging
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

import discord

from bot.config import (
    DEFAULT_VOICE_AI_FALLBACK_MODEL,
    DEFAULT_VOICE_AI_MODEL,
)
from bot.database.models import DEFAULT_WAKE_WORDS, UserEconomy, VoiceAIConfig
from bot.economy.config import VN_TZ
from bot.services.gemini_service import GeminiError
from bot.utils.checks import build_papa_ai_prompt, is_bot_owner_id
from bot.utils.gemini_pool import GeminiKeyClient, GeminiKeyPool

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

MAX_MEMORY_TURNS = 6
MEMORY_TTL_SECONDS = 600.0

VALID_VOICE_INTENTS: frozenset[str] = frozenset(
    {
        "chat",
        "time",
        "balance",
        "server_info",
        "music_play",
        "music_skip",
        "music_pause",
        "music_stop",
        "ignore",
    }
)
MUSIC_INTENTS: frozenset[str] = frozenset(
    {"music_play", "music_skip", "music_pause", "music_stop"}
)

PERSONA_INSTRUCTIONS: dict[str, str] = {
    "friendly": (
        "Phong cách 'Thân thiện': dễ thương, ấm áp, gần gũi và tự nhiên như một người bạn "
        "đồng hành vui vẻ trong phòng thoại Discord."
    ),
    "jarvis": (
        "Phong cách 'Jarvis': trợ lý công nghệ chuyên nghiệp, điềm tĩnh, thông minh, "
        "lịch thiệp và súc tích."
    ),
    "sarcastic": (
        "Phong cách 'Cà khịa': hài hước, lầy lội, châm biếm nhẹ nhàng duyên dáng "
        "nhưng luôn văn minh, lịch sự và không xúc phạm."
    ),
}

VOICE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "wake_detected": {"type": "BOOLEAN"},
        "transcript": {"type": "STRING"},
        "intent": {
            "type": "STRING",
            "enum": [
                "chat",
                "time",
                "balance",
                "server_info",
                "music_play",
                "music_skip",
                "music_pause",
                "music_stop",
                "ignore",
            ],
        },
        "intent_arg": {"type": "STRING"},
        "reply_text": {"type": "STRING"},
    },
    "required": [
        "wake_detected",
        "transcript",
        "intent",
        "intent_arg",
        "reply_text",
    ],
}

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_SPOKEN_STRIP_RE = re.compile(r"(?:https?://|www\.)\S+|[*_~`#<>]+", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")


@dataclass(slots=True, frozen=True)
class VoiceAIResponse:
    wake_detected: bool
    transcript: str
    intent: str
    intent_arg: str
    reply_text: str


@dataclass(slots=True)
class _GuildMemoryBucket:
    turns: list[dict[str, str]] = field(default_factory=list)
    updated_at: float = 0.0


class VoiceConversationMemory:
    def __init__(
        self,
        *,
        max_turns: int = MAX_MEMORY_TURNS,
        ttl_seconds: float = MEMORY_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_turns = max(1, int(max_turns))
        self.ttl_seconds = float(ttl_seconds)
        self.clock = clock
        self._guilds: dict[int, _GuildMemoryBucket] = {}

    def get_history(self, guild_id: int) -> list[dict[str, str]]:
        bucket = self._guilds.get(guild_id)
        if bucket is None:
            return []
        now = self.clock()
        if now - bucket.updated_at > self.ttl_seconds:
            self._guilds.pop(guild_id, None)
            return []
        return [dict(turn) for turn in bucket.turns[-self.max_turns :]]

    def append_turn(
        self,
        guild_id: int,
        speaker_name: str,
        user_text: str,
        reply_text: str,
    ) -> None:
        clean_user = user_text.strip()[:300]
        clean_reply = reply_text.strip()[:400]
        if not clean_user or not clean_reply:
            return
        now = self.clock()
        bucket = self._guilds.get(guild_id)
        if bucket is None or now - bucket.updated_at > self.ttl_seconds:
            bucket = _GuildMemoryBucket()
            self._guilds[guild_id] = bucket
        bucket.turns.append(
            {
                "speaker": speaker_name.strip()[:60] or "Thành viên",
                "user": clean_user,
                "assistant": clean_reply,
            }
        )
        if len(bucket.turns) > self.max_turns:
            bucket.turns = bucket.turns[-self.max_turns :]
        bucket.updated_at = now

    def clear(self, guild_id: int) -> None:
        self._guilds.pop(guild_id, None)


def _fold_accents(text: str) -> str:
    lowered = text.lower().replace("đ", "d")
    decomposed = unicodedata.normalize("NFKD", lowered)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def contains_wake_word(
    transcript: str, wake_words: list[str] | tuple[str, ...] = DEFAULT_WAKE_WORDS
) -> bool:
    if not transcript or not transcript.strip():
        return False
    lowered = transcript.lower()
    folded = _fold_accents(lowered)
    candidates = list(wake_words) if wake_words else list(DEFAULT_WAKE_WORDS)
    for raw_word in candidates:
        word = str(raw_word or "").strip().lower()
        if not word:
            continue
        if word in lowered:
            return True
        folded_word = _fold_accents(word)
        if len(folded_word) >= 4 and folded_word in folded:
            return True
    return any(alias in folded for alias in ("moonys", "moony", "muni"))


def clean_spoken_reply(text: str, *, max_len: int = 380) -> str:
    if not text:
        return ""
    cleaned = _SPOKEN_STRIP_RE.sub(" ", text)
    cleaned = _SPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_len:
        clipped = cleaned[: max_len - 1].rstrip()
        cleaned = f"{clipped}…" if clipped else cleaned[:max_len]
    return cleaned


def parse_voice_ai_json(
    raw_text: str,
    config: VoiceAIConfig | None = None,
) -> VoiceAIResponse:
    stripped = _JSON_FENCE_RE.sub("", (raw_text or "").strip()).strip()
    if not stripped:
        raise ValueError("Empty Gemini JSON payload")
    payload = json.loads(stripped)
    if not isinstance(payload, dict):
        raise TypeError("Gemini payload must be a JSON object")

    transcript = _SPACE_RE.sub(" ", str(payload.get("transcript") or "")).strip()[:500]
    raw_intent = str(payload.get("intent") or "chat").strip().lower()
    intent = raw_intent if raw_intent in VALID_VOICE_INTENTS else "chat"
    intent_arg = _SPACE_RE.sub(" ", str(payload.get("intent_arg") or "")).strip()[:200]
    reply_text = clean_spoken_reply(str(payload.get("reply_text") or ""))

    wake_words = config.wake_words if config is not None else list(DEFAULT_WAKE_WORDS)
    wake_detected = bool(payload.get("wake_detected", False)) or contains_wake_word(
        transcript, wake_words
    )

    if not transcript and intent != "ignore" and not reply_text:
        intent = "ignore"

    return VoiceAIResponse(
        wake_detected=wake_detected,
        transcript=transcript,
        intent=intent,
        intent_arg=intent_arg,
        reply_text=reply_text,
    )


def should_respond_to_utterance(
    response: VoiceAIResponse, config: VoiceAIConfig
) -> bool:
    if config.listen_mode == "tts_only":
        return False
    if response.intent == "ignore" or not response.transcript.strip():
        return False
    return bool(config.listen_mode != "wake_only" or response.wake_detected)


def _build_system_instruction(
    config: VoiceAIConfig,
    *,
    speaker_user_id: int | None = None,
    speaker_name: str = "",
    bot: Moonys | None = None,
) -> str:
    persona_guide = PERSONA_INSTRUCTIONS.get(
        config.persona, PERSONA_INSTRUCTIONS["friendly"]
    )
    wake_list = ", ".join(config.wake_words or list(DEFAULT_WAKE_WORDS))
    base = (
        "Bạn là Moonys, trợ lý giọng nói AI thông minh của máy chủ Discord Moonys.\n"
        f"{persona_guide}\n"
        f"Các từ khóa gọi tên bạn (wake words): {wake_list} (bao gồm biến thể phát âm như Moony, Mú nì, Mu ni).\n"
        "Quy tắc bắt buộc:\n"
        "1. Đặt wake_detected = true nếu người nói gọi tên bạn hoặc hướng câu hỏi trực tiếp tới bạn.\n"
        "2. Ghi lại chính xác lời người nói bằng tiếng Việt trong transcript. Nếu băng ghi chỉ có tiếng ồn, "
        "tiếng thở, nhạc nền hoặc không rõ tiếng người, đặt transcript='', intent='ignore', wake_detected=false, reply_text=''.\n"
        "3. Phân loại intent chính xác:\n"
        "   - 'time': hỏi mấy giờ, ngày tháng hiện tại.\n"
        "   - 'balance': hỏi số dư tiền, ví, ngân hàng hoặc MoonCoin của người nói.\n"
        "   - 'server_info': hỏi số lượng thành viên, bao nhiêu người online hoặc thông tin máy chủ.\n"
        "   - 'music_play': yêu cầu mở/bật/phát nhạc (ghi tên bài hát hoặc ca sĩ vào intent_arg).\n"
        "   - 'music_skip': qua bài, chuyển bài tiếp theo.\n"
        "   - 'music_pause': tạm dừng nhạc.\n"
        "   - 'music_stop': tắt nhạc, dừng phát nhạc.\n"
        "   - 'chat': trò chuyện hoặc hỏi đáp thông thường.\n"
        "4. Trường reply_text PHẢI là câu nói tiếng Việt tự nhiên, ngắn gọn (tối đa 1 đến 3 câu để đọc TTS nhanh gọn), "
        "TUYỆT ĐỐI KHÔNG chứa dấu sao (*), Markdown, code block hay đường dẫn URL. "
        "Không bao giờ tiết lộ khóa API hay token hệ thống."
    )
    papa_rule = build_papa_ai_prompt(speaker_user_id, speaker_name, bot=bot)
    if papa_rule:
        return f"{base}\n5. {papa_rule}"
    return (
        f"{base}\n5. Với người dùng thông thường (không phải Owner BOT / papa), xưng hô lịch sự tự nhiên "
        "theo phong cách đang chọn ('Moonys' hoặc 'mình' và gọi 'bạn'), KHÔNG gọi người khác là papa."
    )


def _history_to_contents(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    contents: list[dict[str, Any]] = []
    for entry in history[-MAX_MEMORY_TURNS:]:
        user_msg = str(entry.get("user") or "").strip()
        assistant_msg = str(entry.get("assistant") or "").strip()
        speaker = str(entry.get("speaker") or "Thành viên").strip()
        if not user_msg or not assistant_msg:
            continue
        contents.append(
            {
                "role": "user",
                "parts": [{"text": f"[{speaker}]: {user_msg[:300]}"}],
            }
        )
        contents.append(
            {
                "role": "model",
                "parts": [
                    {
                        "text": json.dumps(
                            {
                                "wake_detected": True,
                                "transcript": user_msg[:300],
                                "intent": "chat",
                                "intent_arg": "",
                                "reply_text": assistant_msg[:400],
                            },
                            ensure_ascii=False,
                        )
                    }
                ],
            }
        )
    return contents


async def _call_gemini_structured(
    *,
    api_key: str | None,
    model: str,
    system_instruction: str,
    contents: list[dict[str, Any]],
    pool: GeminiKeyPool | None = None,
    fallback_model: str | None = DEFAULT_VOICE_AI_FALLBACK_MODEL,
) -> str:
    active_pool = pool
    if active_pool is None:
        resolved_key = (api_key or "").strip()
        if not resolved_key:
            raise GeminiError("ask.missing")
        active_pool = GeminiKeyPool(keys_file=None, env_api_key=resolved_key)
    elif active_pool.total_keys == 0 and not active_pool.has_available_keys:
        raise GeminiError("ask.missing")

    primary = (model or DEFAULT_VOICE_AI_MODEL).strip() or DEFAULT_VOICE_AI_MODEL
    generation_config: dict[str, Any] = {
        "responseMimeType": "application/json",
        "responseSchema": VOICE_RESPONSE_SCHEMA,
        "temperature": 0.6,
        "maxOutputTokens": 512,
    }

    async def _invoke(client: GeminiKeyClient, active_model: str) -> str:
        data = await client.generate_content(
            active_model,
            contents=contents,
            system_instruction=system_instruction,
            generation_config=generation_config,
            timeout=20.0,
        )
        raw_candidates = data.get("candidates") or []
        if not raw_candidates:
            if data.get("promptFeedback", {}).get("blockReason"):
                raise GeminiError("ask.blocked")
            raise GeminiError("ask.empty_response")
        parts = raw_candidates[0].get("content", {}).get("parts", [])
        raw_text = "".join(
            str(part.get("text", "")) for part in parts if not part.get("thought")
        )
        if not raw_text.strip():
            raise GeminiError("ask.empty_response")
        return raw_text

    return await active_pool.execute(
        _invoke,
        primary_model=primary,
        fallback_model=fallback_model,
    )


async def analyze_voice_utterance(
    wav_bytes: bytes,
    speaker_name: str,
    config: VoiceAIConfig,
    history: list[dict[str, Any]],
    *,
    api_key: str | None = None,
    model: str = DEFAULT_VOICE_AI_MODEL,
    pool: GeminiKeyPool | None = None,
    fallback_model: str | None = DEFAULT_VOICE_AI_FALLBACK_MODEL,
    speaker_user_id: int | None = None,
    bot: Moonys | None = None,
) -> VoiceAIResponse:
    if not wav_bytes:
        return VoiceAIResponse(
            wake_detected=False,
            transcript="",
            intent="ignore",
            intent_arg="",
            reply_text="",
        )
    b64_wav = base64.b64encode(wav_bytes).decode("ascii")
    contents = _history_to_contents(history)
    papa_note = (
        " (Đây là papa / Owner BOT của bạn, hãy gọi 'papa' và tự xưng 'con'.)"
        if is_bot_owner_id(speaker_user_id, bot=bot)
        else ""
    )
    prompt_context = (
        f"Người đang nói trong phòng thoại: {speaker_name}{papa_note}. "
        f"Chế độ nghe hiện tại: {config.listen_mode}. "
        "Hãy nghe đoạn âm thanh đính kèm, trích xuất lời nói và trả về đúng JSON schema."
    )
    contents.append(
        {
            "role": "user",
            "parts": [
                {"inlineData": {"mimeType": "audio/wav", "data": b64_wav}},
                {"text": prompt_context},
            ],
        }
    )
    raw = await _call_gemini_structured(
        api_key=api_key,
        model=model,
        system_instruction=_build_system_instruction(
            config,
            speaker_user_id=speaker_user_id,
            speaker_name=speaker_name,
            bot=bot,
        ),
        contents=contents,
        pool=pool,
        fallback_model=fallback_model,
    )
    try:
        return parse_voice_ai_json(raw, config)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        log.warning("Failed to parse Gemini Voice AI JSON (%s); raw=%r", exc, raw[:200])
        raise GeminiError("ask.failed") from exc


async def ask_voice_ai_text(
    question: str,
    speaker_name: str,
    config: VoiceAIConfig,
    history: list[dict[str, Any]],
    *,
    api_key: str | None = None,
    model: str = DEFAULT_VOICE_AI_MODEL,
    pool: GeminiKeyPool | None = None,
    fallback_model: str | None = DEFAULT_VOICE_AI_FALLBACK_MODEL,
    speaker_user_id: int | None = None,
    bot: Moonys | None = None,
) -> VoiceAIResponse:
    clean_q = question.strip()[:600]
    if not clean_q:
        return VoiceAIResponse(
            wake_detected=True,
            transcript="",
            intent="ignore",
            intent_arg="",
            reply_text="",
        )
    contents = _history_to_contents(history)
    papa_note = (
        " (papa của bạn)" if is_bot_owner_id(speaker_user_id, bot=bot) else ""
    )
    contents.append(
        {
            "role": "user",
            "parts": [
                {
                    "text": (
                        f"Người hỏi ({speaker_name}{papa_note}) gửi câu hỏi trực tiếp tới Moonys: "
                        f"{clean_q}\nHãy đặt wake_detected=true và trả về đúng JSON schema."
                    )
                }
            ],
        }
    )
    raw = await _call_gemini_structured(
        api_key=api_key,
        model=model,
        system_instruction=_build_system_instruction(
            config,
            speaker_user_id=speaker_user_id,
            speaker_name=speaker_name,
            bot=bot,
        ),
        contents=contents,
        pool=pool,
        fallback_model=fallback_model,
    )
    try:
        parsed = parse_voice_ai_json(raw, config)
    except (ValueError, TypeError, json.JSONDecodeError):
        fallback = clean_spoken_reply(raw)
        if not fallback:
            raise GeminiError("ask.failed") from None
        return VoiceAIResponse(
            wake_detected=True,
            transcript=clean_q,
            intent="chat",
            intent_arg="",
            reply_text=fallback,
        )
    return VoiceAIResponse(
        wake_detected=True,
        transcript=parsed.transcript or clean_q,
        intent="chat" if parsed.intent == "ignore" else parsed.intent,
        intent_arg=parsed.intent_arg,
        reply_text=parsed.reply_text,
    )


def _format_vn_number(amount: int) -> str:
    return f"{max(0, int(amount)):,}".replace(",", ".")


async def execute_voice_intent(
    bot: Moonys,
    guild: discord.Guild,
    voice_channel: discord.VoiceChannel | discord.StageChannel | None,
    speaker: discord.Member | discord.User,
    response: VoiceAIResponse,
    *,
    now_dt: datetime | None = None,
) -> str:
    intent = response.intent
    speaker_name = getattr(speaker, "display_name", None) or speaker.name
    is_papa = is_bot_owner_id(getattr(speaker, "id", None), bot=bot)

    if intent == "time":
        current = (now_dt or datetime.now(VN_TZ)).astimezone(VN_TZ)
        if is_papa:
            return (
                f"Dạ papa, bây giờ là {current.hour} giờ {current.minute:02d} phút, "
                f"ngày {current.day} tháng {current.month} năm {current.year} theo giờ Việt Nam ạ!"
            )
        return (
            f"Bây giờ là {current.hour} giờ {current.minute:02d} phút, "
            f"ngày {current.day} tháng {current.month} năm {current.year} theo giờ Việt Nam nhé!"
        )

    if intent == "balance":
        wallet = await bot.db.get(UserEconomy, guild.id, speaker.id)
        cash = max(0, int(wallet.wallet))
        bank = max(0, int(wallet.bank))
        total = cash + bank
        if is_papa:
            if getattr(wallet, "infinite_balance", False):
                return (
                    f"Dạ papa, ví của papa đang bật chế độ vô cực MoonCoin "
                    f"cùng {_format_vn_number(bank)} MoonCoin trong ngân hàng ạ!"
                )
            return (
                f"Dạ papa, papa hiện có {_format_vn_number(cash)} MoonCoin trong ví "
                f"và {_format_vn_number(bank)} MoonCoin trong ngân hàng, "
                f"tổng cộng {_format_vn_number(total)} MoonCoin ạ!"
            )
        return (
            f"{speaker_name} hiện có {_format_vn_number(cash)} MoonCoin trong ví "
            f"và {_format_vn_number(bank)} MoonCoin trong ngân hàng, "
            f"tổng cộng {_format_vn_number(total)} MoonCoin nhé!"
        )

    if intent == "server_info":
        members = list(guild.members)
        total_members = guild.member_count or len(members)
        online_members = sum(
            1
            for member in members
            if getattr(member, "status", discord.Status.offline)
            is not discord.Status.offline
        )
        if online_members > 0:
            if is_papa:
                return (
                    f"Dạ papa, máy chủ {guild.name} hiện có {_format_vn_number(total_members)} thành viên, "
                    f"trong đó có {_format_vn_number(online_members)} người đang trực tuyến ạ!"
                )
            return (
                f"Máy chủ {guild.name} hiện có {_format_vn_number(total_members)} thành viên, "
                f"trong đó có {_format_vn_number(online_members)} người đang trực tuyến nhé!"
            )
        if is_papa:
            return (
                f"Dạ papa, máy chủ {guild.name} hiện có tổng cộng "
                f"{_format_vn_number(total_members)} thành viên ạ!"
            )
        return (
            f"Máy chủ {guild.name} hiện có tổng cộng "
            f"{_format_vn_number(total_members)} thành viên nhé!"
        )

    if intent in MUSIC_INTENTS:
        bot.dispatch(
            "moonys_voice_music_intent",
            guild,
            voice_channel,
            speaker,
            intent,
            response.intent_arg,
        )
        if bot.get_cog("Music") is not None:
            if response.reply_text:
                return response.reply_text
            if intent == "music_play" and response.intent_arg:
                return (
                    f"Dạ papa, con đã chuyển yêu cầu phát bài {response.intent_arg} ngay rồi ạ!"
                    if is_papa
                    else f"Đã chuyển yêu cầu phát bài {response.intent_arg} cho bộ phát nhạc nhé!"
                )
            return (
                "Dạ papa, con đã điều chỉnh bộ phát nhạc theo ý papa rồi ạ!"
                if is_papa
                else "Đã chuyển lệnh điều khiển nhạc cho hệ thống âm nhạc rồi nhé!"
            )
        if intent == "music_play" and response.intent_arg:
            return (
                f"Dạ papa, con đã nhận yêu cầu mở bài {response.intent_arg}, mô-đun phát nhạc sẽ sẵn sàng kết nối ngay ạ!"
                if is_papa
                else (
                    f"Moonys đã nhận yêu cầu mở bài {response.intent_arg}, "
                    "mô-đun phát nhạc đang sẵn sàng kết nối và sẽ sớm được tích hợp nhé!"
                )
            )
        return (
            "Dạ papa, cổng điều khiển âm nhạc của con đã sẵn sàng và sẽ sớm được kích hoạt ạ!"
            if is_papa
            else (
                "Cổng điều khiển âm nhạc của Moonys đã sẵn sàng "
                "và mô-đun phát nhạc sẽ sớm được tích hợp vào phòng thoại nhé!"
            )
        )

    if response.reply_text:
        return response.reply_text
    if is_papa:
        return "Dạ papa, con đang nghe đây ạ, papa cần con giúp gì nè?"
    return "Moonys đang nghe đây, bạn cần mình giúp gì nào?"
