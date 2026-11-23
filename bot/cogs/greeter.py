from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import QuarantineSnapshot
from bot.ui.greeter_v2 import GreeterPanelView
from bot.utils.checks import (
    MoonCog,
    check_guild_owner,
    guild_of,
    hybrid,
    require_admin,
)
from bot.utils.discord_io import api
from bot.utils.greeter_helper import dispatch_greeter_slot

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)


class Greeter(MoonCog):
    async def _assign_auto_roles(
        self, member: discord.Member, role_ids: list[int]
    ) -> list[discord.Role]:
        if not role_ids:
            return []
        roles_to_add: list[discord.Role] = []
        for role_id in role_ids:
            role = member.guild.get_role(role_id)
            if (
                role is None
                or role.is_default()
                or role.managed
                or not role.is_assignable()
                or role in member.roles
            ):
                continue
            roles_to_add.append(role)
        if not roles_to_add:
            return []
        try:
            await member.add_roles(
                *roles_to_add,
                reason="Moonys BOT • Tự động cấp Auto-Role khi thành viên tham gia",
            )
            return roles_to_add
        except (discord.Forbidden, discord.HTTPException) as exc:
            log.warning(
                "Không thể cấp Auto-Role cho %s tại server %s: %s",
                member.id,
                member.guild.id,
                exc,
            )
            return []

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        config = await self.bot.db.config(member.guild.id)
        greeter = config.greeter
        if greeter.auto_role_ids:
            async with self.bot.locks.for_key(("case", member.guild.id, member.id)):
                if not await self.bot.db.find(QuarantineSnapshot, member.guild.id, member.id):
                    role_ids = greeter.auto_role_ids
                    if config.verify_initialized and config.verify_member_role_id:
                        role_ids = [
                            rid for rid in role_ids if rid != config.verify_member_role_id
                        ]
                    if role_ids:
                        await self._assign_auto_roles(member, role_ids)
        if greeter.welcome_1_enabled and greeter.welcome_1_channel_id:
            await dispatch_greeter_slot(
                member.guild,
                greeter,
                "welcome_1",
                member,
                lang=config.language,
                bot=self.bot,
            )
        if greeter.welcome_2_enabled and greeter.welcome_2_channel_id:
            await dispatch_greeter_slot(
                member.guild,
                greeter,
                "welcome_2",
                member,
                lang=config.language,
                bot=self.bot,
            )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if member.bot:
            return
        config = await self.bot.db.config(member.guild.id)
        greeter = config.greeter
        if greeter.goodbye_enabled and greeter.goodbye_channel_id:
            await dispatch_greeter_slot(
                member.guild,
                greeter,
                "goodbye",
                member,
                lang=config.language,
                bot=self.bot,
            )

    @hybrid(name="welcome", aliases=["greeter", "wlc"])
    @app_commands.default_permissions(administrator=True)
    async def welcome_panel(self, ctx: commands.Context[Any]) -> None:
        """Mở bảng cấu hình Chào mừng 2 kênh, Tạm biệt & Auto-Role (Components V2)."""
        guild = guild_of(ctx)
        if not await check_guild_owner(self.bot, guild, ctx.author):
            require_admin(ctx.author)
        if ctx.interaction is not None:
            await api(
                "Mở bảng cấu hình Chào mừng & Tạm biệt",
                ctx.interaction.response.defer(ephemeral=True, thinking=True),
            )
            config = await self.bot.db.config(guild.id)
            view = GreeterPanelView(self.bot, guild, ctx.author.id, config)
            sent_slash = await api(
                "Hiển thị bảng cấu hình Chào mừng & Tạm biệt",
                ctx.interaction.edit_original_response(view=view),
            )
            view.message = sent_slash
            return

        config = await self.bot.db.config(guild.id)
        view = GreeterPanelView(self.bot, guild, ctx.author.id, config)
        sent_prefix = await api(
            "Hiển thị bảng cấu hình Chào mừng & Tạm biệt",
            ctx.send(view=view),
        )
        view.message = sent_prefix


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Greeter(bot))
