from __future__ import annotations

import base64
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from bot.services.gemini_service import (
    QUESTION_LIMIT,
    GeminiError,
    clamp,
    generate,
)
from bot.services.gemini_service import (
    SYSTEM as GEMINI_DEFAULT_SYSTEM,
)
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.utils.checks import MoonCog, build_papa_ai_prompt, guild_of, hybrid
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

_MAX_VISION_IMAGES = 2
_MAX_VISION_BYTES = 4 * 1024 * 1024
_IMAGE_EXT_MIMES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _detect_image_mime(attachment: discord.Attachment) -> str | None:
    ctype = (getattr(attachment, "content_type", None) or "").split(";", 1)[0].strip().lower()
    if ctype in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
        return ctype
    filename = (getattr(attachment, "filename", None) or "").lower()
    for ext, mime in _IMAGE_EXT_MIMES.items():
        if filename.endswith(ext):
            return mime
    return None


class Ask(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.active: set[tuple[int, int]] = set()
        self.last: dict[tuple[int, int], float] = {}
        self.history: OrderedDict[int, tuple[int, int, int, list[tuple[str, str]]]] = OrderedDict()

    async def _collect_attachments_and_reply_context(
        self,
        ctx: commands.Context[Any],
        *,
        has_history_turns: bool,
    ) -> tuple[str, list[dict[str, Any]]]:
        msg = getattr(ctx, "message", None)
        raw_attachments: list[discord.Attachment] = list(
            getattr(msg, "attachments", None) or []
        )
        reply_quote = ""

        reference = getattr(msg, "reference", None)
        resolved = getattr(reference, "resolved", None)
        if isinstance(resolved, discord.Message):
            if not raw_attachments and getattr(resolved, "attachments", None):
                raw_attachments = list(resolved.attachments)
            if not has_history_turns:
                ref_content = (getattr(resolved, "content", None) or "").strip()
                if ref_content:
                    author_name = getattr(
                        getattr(resolved, "author", None), "display_name", "Thành viên"
                    )
                    reply_quote = f"[Ngữ cảnh tin nhắn được trả lời từ {author_name}]: {clamp(ref_content, 600)}"

        image_parts: list[dict[str, Any]] = []
        for att in raw_attachments:
            if len(image_parts) >= _MAX_VISION_IMAGES:
                break
            mime = _detect_image_mime(att)
            size = int(getattr(att, "size", 0) or 0)
            if mime is None or size <= 0 or size > _MAX_VISION_BYTES:
                continue
            try:
                raw_bytes = await att.read()
            except (discord.HTTPException, OSError):
                continue
            if not raw_bytes or len(raw_bytes) > _MAX_VISION_BYTES:
                continue
            image_parts.append(
                {
                    "inlineData": {
                        "mimeType": mime,
                        "data": base64.b64encode(raw_bytes).decode("ascii"),
                    }
                }
            )
        return reply_quote, image_parts

    @hybrid("UTILITY")
    async def ask(
        self,
        ctx: commands.Context[Any],
        private: bool | None = None,
        *,
        question: str = "",
    ) -> None:
        """Hỏi Moonys bằng Gemini. Với prefix, nhập true trước câu hỏi để yêu cầu riêng tư."""
        guild = guild_of(ctx)
        private = bool(private)
        lang = await guild_lang(self.bot, guild.id)
        identity = (guild.id, ctx.author.id)
        clean_question = clamp(question, QUESTION_LIMIT)
        msg_attachments = list(getattr(getattr(ctx, "message", None), "attachments", None) or [])
        if not clean_question and not msg_attachments:
            await ComponentV2Factory.send_v2(
                ctx,
                ComponentV2Factory.build_card(
                    title=t(lang, "ask.title"),
                    sections=[t(lang, "ask.empty")],
                    accent_color=V2Palette.WARNING,
                ),
                private=True,
            )
            return
        if private and ctx.interaction is None:
            await ComponentV2Factory.send_v2(
                ctx,
                ComponentV2Factory.build_card(
                    title=t(lang, "ask.title"),
                    sections=[t(lang, "ask.private_prefix")],
                    accent_color=V2Palette.WARNING,
                ),
            )
            return
        if not self.bot.gemini_pool.has_available_keys and self.bot.gemini_pool.total_keys == 0:
            await ComponentV2Factory.send_v2(
                ctx,
                ComponentV2Factory.build_card(
                    title=t(lang, "ask.title"),
                    sections=[t(lang, "ask.missing")],
                    accent_color=V2Palette.WARNING,
                ),
                private=private,
            )
            return
        now = time.monotonic()
        if identity in self.active or now - self.last.get(identity, -100) < 10:
            await ComponentV2Factory.send_v2(
                ctx,
                ComponentV2Factory.build_card(
                    title=t(lang, "ask.title"),
                    sections=[t(lang, "ask.busy")],
                    accent_color=V2Palette.WARNING,
                ),
                private=True,
            )
            return
        self.active.add(identity)
        self.last[identity] = now
        try:
            if ctx.interaction:
                await ctx.defer(ephemeral=private)
            else:
                await ctx.typing()
            turns: list[tuple[str, str]] = []
            reference = getattr(ctx.message, "reference", None)
            previous = self.history.get(getattr(reference, "message_id", 0))
            has_history = bool(
                previous and previous[:3] == (guild.id, ctx.channel.id, ctx.author.id)
            )
            if has_history and previous is not None:
                turns = previous[3]

            reply_quote, image_parts = await self._collect_attachments_and_reply_context(
                ctx, has_history_turns=has_history
            )
            display_question = clean_question or "Phân tích hình ảnh đính kèm"
            prompt_question = (
                f"{reply_quote}\n\n{display_question}"
                if reply_quote
                else display_question
            )
            events_cog = self.bot.get_cog("TetEvents")
            if events_cog is not None and hasattr(
                events_cog, "get_arg_npc_prompt_prefix"
            ):
                npc_prefix = await events_cog.get_arg_npc_prompt_prefix(
                    guild.id, display_question
                )
                if npc_prefix:
                    prompt_question = f"{npc_prefix}{prompt_question}"
            extra_kwargs: dict[str, Any] = {
                "pool": self.bot.gemini_pool,
                "fallback_model": self.bot.settings.voice_ai_fallback_model,
            }
            papa_rule = build_papa_ai_prompt(
                ctx.author.id,
                getattr(ctx.author, "display_name", ""),
                bot=self.bot,
            )
            if papa_rule:
                extra_kwargs["system_instruction"] = f"{GEMINI_DEFAULT_SYSTEM}\n{papa_rule}"
            if image_parts:
                extra_kwargs["image_parts"] = image_parts
            try:
                answer = await generate(
                    None,
                    self.bot.settings.gemini_model,
                    prompt_question,
                    turns,
                    **extra_kwargs,
                )
            except GeminiError as exc:
                accent = (
                    V2Palette.WARNING
                    if exc.key in {"ask.missing", "ask.quota", "ask.timeout"}
                    else V2Palette.DANGER
                )
                await ComponentV2Factory.send_v2(
                    ctx,
                    ComponentV2Factory.build_card(
                        title=t(lang, "ask.title"),
                        sections=[t(lang, exc.key)],
                        accent_color=accent,
                    ),
                    private=private,
                )
                return
            model = getattr(answer, "model", self.bot.settings.gemini_model)
            view = ComponentV2Factory.build_card(
                title=t(lang, "ask.title"),
                subtitle=model[:100],
                sections=[
                    t(lang, "ask.question", question=clamp(display_question, 900)),
                    t(lang, "ask.answer", answer=answer),
                ],
            )
            sent = await ComponentV2Factory.send_v2(
                ctx,
                view,
                private=private,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if sent is not None and not private:
                self.history[sent.id] = (
                    guild.id,
                    ctx.channel.id,
                    ctx.author.id,
                    (turns + [(display_question, answer)])[-3:],
                )
                while len(self.history) > 500:
                    self.history.popitem(last=False)
        finally:
            self.active.discard(identity)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Ask(bot))
