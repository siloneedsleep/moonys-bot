from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from bot.utils.discord_io import failure


class MoonysTree(app_commands.CommandTree):
    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        await failure(interaction, error)


async def sync_guild_commands(
    bot: commands.Bot, guild_id: int
) -> tuple[int, list[app_commands.AppCommand]]:
    guild = discord.Object(id=guild_id)
    bot.tree.copy_global_to(guild=guild)
    synced = await bot.tree.sync(guild=guild)
    if bot.application_id:
        # Clear stale Discord registrations while retaining local command definitions.
        await bot.http.bulk_upsert_global_commands(bot.application_id, [])
    return guild_id, synced
