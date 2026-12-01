from __future__ import annotations

import time
from collections import OrderedDict
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from bot.services.gemini_service import QUESTION_LIMIT, GeminiError, clamp, generate
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys


class Ask(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.active: set[tuple[int, int]] = set()
        self.last: dict[tuple[int, int], float] = {}
        self.history: OrderedDict[int, tuple[int, int, int, list[tuple[str, str]]]] = OrderedDict()

    @hybrid("UTILITY")
    async def ask(self, ctx: commands.Context, private: bool | None = None, *, question: str) -> None:
        """Hỏi Moonys bằng Gemini. Với prefix, nhập true trước câu hỏi để yêu cầu riêng tư."""
        guild = guild_of(ctx)
        private = bool(private)
        lang = await guild_lang(self.bot, guild.id)
        identity = (guild.id, ctx.author.id)
        question = clamp(question, QUESTION_LIMIT)
        if not question:
            await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title=t(lang, "ask.title"), sections=[t(lang, "ask.empty")]), private=True)
            return
        if private and ctx.interaction is None:
            await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title=t(lang, "ask.title"), sections=[t(lang, "ask.private_prefix")]))
            return
        now = time.monotonic()
        if identity in self.active or now - self.last.get(identity, -100) < 10:
            await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title=t(lang, "ask.title"), sections=[t(lang, "ask.busy")]), private=True)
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
            if previous and previous[:3] == (guild.id, ctx.channel.id, ctx.author.id):
                turns = previous[3]
            try:
                answer = await generate(
                    self.bot.settings.gemini_api_key,
                    self.bot.settings.gemini_model,
                    question,
                    turns,
                    pool=getattr(self.bot, "gemini_pool", None),
                )
            except GeminiError as exc:
                await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title=t(lang, "ask.title"), sections=[t(lang, exc.key)]), private=private)
                return
            model = getattr(answer, "model", self.bot.settings.gemini_model)
            view = ComponentV2Factory.build_card(title=t(lang, "ask.title"), subtitle=model[:100], sections=[t(lang, "ask.question", question=clamp(question, 900)), t(lang, "ask.answer", answer=answer)])
            sent = await ComponentV2Factory.send_v2(ctx, view, private=private, allowed_mentions=discord.AllowedMentions.none())
            if sent is not None and not private:
                self.history[sent.id] = (guild.id, ctx.channel.id, ctx.author.id, (turns + [(question, answer)])[-3:])
                while len(self.history) > 500:
                    self.history.popitem(last=False)
        finally:
            self.active.discard(identity)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Ask(bot))
