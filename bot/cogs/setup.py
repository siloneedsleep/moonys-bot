from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands

from bot.ui.setup_v2 import SetupView
from bot.utils.checks import MoonCog, guild_of, is_guild_owner, require_guild_owner
from bot.utils.discord_io import api

if TYPE_CHECKING:
    from bot.main import Moonys


class Setup(MoonCog):
    @app_commands.command(
        name="setup", description="Cấu hình bảo mật, kinh tế và hôn nhân cho server."
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    async def panel(self, interaction: discord.Interaction) -> None:
        await require_guild_owner(self.bot, guild_of(interaction), interaction.user)
        await api(
            "Mở bảng cài đặt", interaction.response.defer(ephemeral=True, thinking=True)
        )
        config = await self.bot.db.config(guild_of(interaction).id)
        await api(
            "Hiển thị bảng cài đặt",
            interaction.edit_original_response(
                view=SetupView(self.bot, interaction.user.id, config)
            ),
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Setup(bot))
