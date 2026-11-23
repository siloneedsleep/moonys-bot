from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from bot.config import ALLOWED_GUILD_ID
from bot.utils.discord_io import Problem, failure


class MoonysTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id != ALLOWED_GUILD_ID:
            await failure(interaction, Problem.from_key("guard.err.guild"))
            return False
        return True

    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        await failure(interaction, error)


async def sync_guild_commands(
    bot: commands.Bot,
) -> tuple[int, list[app_commands.AppCommand]]:
    guild = discord.Object(id=ALLOWED_GUILD_ID)
    bot.tree.copy_global_to(guild=guild)
    synced = await bot.tree.sync(guild=guild)
    return ALLOWED_GUILD_ID, synced
