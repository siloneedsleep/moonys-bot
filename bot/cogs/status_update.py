from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from bot.services.gemini_service import GeminiError
from bot.services.status_update import (
    detect_notification_role,
    generate_status,
    git_summary,
)
from bot.ui.status_update_v2 import StatusPreview
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.utils.checks import MoonCog, guild_of, is_guild_owner, require_guild_owner
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys


class StatusUpdate(MoonCog):
    @commands.command(name="upstatus", aliases=["updatestatus", "botstatus"])
    @is_guild_owner()
    async def upstatus(self, ctx: commands.Context, *, notes: str = "") -> None:
        """Soạn, xem trước và đăng thông báo cập nhật."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        loading = ComponentV2Factory.build_card(title=t(lang, "status.title"), sections=[t(lang, "status.loading")])
        message = await ComponentV2Factory.send_v2(ctx, loading, allowed_mentions=discord.AllowedMentions.none())
        notes = notes.strip() or await git_summary()
        try:
            if not notes:
                raise GeminiError("status.no_notes")
            draft = await generate_status(
                None,
                self.bot.settings.gemini_status_model,
                notes,
                pool=self.bot.gemini_pool,
                fallback_model=self.bot.settings.voice_ai_fallback_model,
            )
        except GeminiError as exc:
            accent = V2Palette.WARNING if exc.key == "ask.missing" else V2Palette.DANGER
            view = ComponentV2Factory.build_card(title=t(lang, "status.title"), sections=[t(lang, exc.key)], accent_color=accent)
        else:
            role = detect_notification_role(guild.roles)
            view = StatusPreview(self.bot, guild, ctx.author.id, draft, notes, role.id if role else None, lang)
        if message is not None:
            if isinstance(view, StatusPreview):
                view.message = message
            await message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())

    @upstatus.error
    async def upstatus_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        lang = await guild_lang(self.bot, ctx.guild.id if ctx.guild else None)
        key = "status.denied" if isinstance(error, commands.CheckFailure) else "pick.failed"
        view = ComponentV2Factory.build_card(title=t(lang, "status.title"), sections=[t(lang, key)], accent_color=V2Palette.DANGER)
        await ComponentV2Factory.send_v2(ctx, view, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: Moonys) -> None:
    await bot.add_cog(StatusUpdate(bot))
