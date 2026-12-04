from __future__ import annotations

import secrets
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import PickRolePanel
from bot.ui.pick_role_v2 import PickRoleBuilder, admin_allowed
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import MoonCog, guild_of
from bot.utils.discord_io import Problem, attempt
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys


def pick_group(callback: Callable[..., Any]) -> commands.Group[Any, ..., Any]:
    return commands.group(name="pickrole", invoke_without_command=True)(callback)


def pick_subcommand(
    group: commands.Group[Any, ..., Any], name: str
) -> Callable[..., commands.Command[Any, ..., Any]]:
    return group.command(name=name)


class PickRole(MoonCog):
    async def check_admin(self, ctx: commands.Context) -> discord.Guild:
        guild = guild_of(ctx)
        if not await admin_allowed(self.bot, guild, ctx.author):
            raise Problem.from_key("pick.denied")
        return guild

    async def reply(self, ctx: commands.Context, key: str, **kwargs: Any) -> None:
        lang = await guild_lang(self.bot, ctx.guild.id if ctx.guild else None)
        view = ComponentV2Factory.build_card(title=t(lang, "pick.title"), sections=[t(lang, key, **kwargs)])
        await ComponentV2Factory.send_v2(ctx, view, private=ctx.interaction is not None, allowed_mentions=discord.AllowedMentions.none())

    @pick_group
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    async def pickrole(self, ctx: commands.Context) -> None:
        """Tạo và quản lý bảng tự chọn vai trò."""
        await self.check_admin(ctx)
        await self.reply(ctx, "pick.usage")

    @pick_subcommand(pickrole, "create")
    async def create(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        """Tạo bảng vai trò trong kênh được chọn."""
        guild = await self.check_admin(ctx)
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel) or target.guild.id != guild.id:
            raise Problem.from_key("pick.channel_invalid")
        panel_id = secrets.randbits(40) + 1
        while await self.bot.db.find(PickRolePanel, guild.id, panel_id) is not None:
            panel_id = secrets.randbits(40) + 1
        panel = PickRolePanel(guild.id, panel_id, channel_id=target.id)
        lang = await guild_lang(self.bot, guild.id)
        builder = PickRoleBuilder(self.bot, guild, ctx.author.id, panel, lang)
        builder.interaction = ctx.interaction
        await ComponentV2Factory.send_v2(ctx, builder, private=ctx.interaction is not None, allowed_mentions=discord.AllowedMentions.none())

    @pick_subcommand(pickrole, "edit")
    async def edit(self, ctx: commands.Context, panel_id: int) -> None:
        """Sửa bảng đã đăng theo mã."""
        guild = await self.check_admin(ctx)
        panel = await self.bot.db.find(PickRolePanel, guild.id, panel_id)
        if panel is None:
            raise Problem.from_key("pick.unavailable")
        builder = PickRoleBuilder(self.bot, guild, ctx.author.id, panel, await guild_lang(self.bot, guild.id))
        builder.interaction = ctx.interaction
        await ComponentV2Factory.send_v2(ctx, builder, private=ctx.interaction is not None, allowed_mentions=discord.AllowedMentions.none())

    @pick_subcommand(pickrole, "list")
    async def list_panels(self, ctx: commands.Context) -> None:
        """Xem các bảng vai trò đã đăng."""
        guild = await self.check_admin(ctx)
        rows = await self.bot.db.ranked(PickRolePanel, guild.id, None)
        details = "\n".join(f"`{row['id']}` · <#{row['channel_id']}> · {discord.utils.escape_markdown(row['title'][:80])}" for row in rows[:25]) or "—"
        await self.reply(ctx, "pick.list", panels=details)

    @pick_subcommand(pickrole, "delete")
    async def delete(self, ctx: commands.Context, panel_id: int) -> None:
        """Xóa bảng đã đăng theo mã."""
        guild = await self.check_admin(ctx)
        async with self.bot.locks.for_key(("pickrole-panel", guild.id, panel_id)):
            panel = await self.bot.db.find(PickRolePanel, guild.id, panel_id)
            if panel is None:
                raise Problem.from_key("pick.unavailable")
            await self.bot.db.delete(panel)
            channel = guild.get_channel(panel.channel_id)
            if isinstance(channel, discord.TextChannel) and panel.message_id:
                try:
                    message = await channel.fetch_message(panel.message_id)
                except discord.HTTPException:
                    pass
                else:
                    await attempt("Xóa bảng tự chọn vai trò", message.delete())
        await self.reply(ctx, "pick.deleted", panel_id=panel_id)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(PickRole(bot))
