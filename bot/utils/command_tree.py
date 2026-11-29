from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from bot.config import ALLOWED_GUILD_ID
from bot.ui.command_errors_v2 import (
    MEMBER_V2_COMMANDS,
    announcement_command_error,
    member_command_error,
)
from bot.utils.discord_io import Problem, failure

log = logging.getLogger(__name__)


class MoonysTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id != ALLOWED_GUILD_ID:
            await failure(interaction, Problem.from_key("guard.err.guild"))
            return False
        return True

    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        command = interaction.command
        root = command.qualified_name.split()[0] if command else ""
        if root in MEMBER_V2_COMMANDS:
            await member_command_error(interaction, error)
            return
        if root in {"update", "vote"}:
            await announcement_command_error(interaction, error, root)
            return
        await failure(interaction, error)


async def sync_global_commands(
    bot: commands.Bot,
) -> tuple[list[int], list[app_commands.AppCommand]]:
    guild_ids: list[int] = [ALLOWED_GUILD_ID]
    dev_guild_id = getattr(getattr(bot, "settings", None), "dev_guild_id", None)
    if isinstance(dev_guild_id, int) and dev_guild_id not in guild_ids:
        guild_ids.append(dev_guild_id)

    cleared_guilds: list[int] = []
    for guild_id in guild_ids:
        target_guild = discord.Object(id=guild_id)
        bot.tree.clear_commands(guild=target_guild)
        try:
            await bot.tree.sync(guild=target_guild)
            cleared_guilds.append(guild_id)
        except (discord.HTTPException, discord.RateLimited) as exc:
            log.warning(
                "Không thể xóa lệnh cục bộ cũ tại server %s (%s). "
                "Tiếp tục đồng bộ lệnh Slash Global.",
                guild_id,
                exc,
            )

    synced = await bot.tree.sync()
    return cleared_guilds, synced
