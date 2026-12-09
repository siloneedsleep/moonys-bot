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
        from typing import cast

        from bot.main import Moonys
        from bot.utils.ban_guard import check_bot_ban, enforce_bot_ban
        from bot.utils.checks import check_bot_commands_lock, is_owner_equivalent
        from bot.utils.debt_guard import (
            enforce_debt_command_lock,
            set_active_notification_channel,
        )

        bot = cast(Moonys, interaction.client)
        if interaction.type is discord.InteractionType.autocomplete:
            if interaction.guild is not None and not await is_owner_equivalent(
                bot, interaction.guild, interaction.user
            ):
                cfg = await bot.db.config(interaction.guild.id)
                if cfg.bot_commands_locked:
                    return False
                ac_cmd = interaction.command
                ac_name = getattr(ac_cmd, "qualified_name", "") or "autocomplete"
                if (
                    await check_bot_ban(
                        bot, interaction.guild, interaction.user, ac_name, cmd=ac_cmd
                    )
                    is not None
                ):
                    return False
            return True

        await check_bot_commands_lock(interaction)
        await enforce_bot_ban(interaction)
        await enforce_debt_command_lock(interaction)
        set_active_notification_channel(
            interaction.channel
            if isinstance(interaction.channel, discord.abc.Messageable)
            else None
        )
        cmd = interaction.command
        if cmd is not None and not isinstance(cmd, commands.hybrid.HybridAppCommand):
            category = cmd.extras.get("category")
            if category and isinstance(interaction.user, discord.Member):
                from bot.ui.v2_factory import ComponentV2Factory, V2Palette
                from bot.utils.checks import restriction
                from bot.utils.i18n import guild_lang, t

                reason = await restriction(
                    bot, interaction.user, interaction.channel, str(category)
                )
                if reason:
                    lang = await guild_lang(bot, interaction.guild_id)
                    view = ComponentV2Factory.build_card(
                        title=t(lang, "checks.command_restricted_title"),
                        sections=[reason],
                        accent_color=V2Palette.WARNING,
                        lang=lang,
                    )
                    await ComponentV2Factory.send_v2(
                        interaction,
                        view,
                        private=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return False
        return True

    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        from bot.utils.ban_guard import BotBannedError
        from bot.utils.checks import BotCommandsLockedError
        from bot.utils.debt_guard import DebtLockedError
        from bot.utils.event_gate import TetEventLockedError

        if isinstance(
            error,
            (
                BotCommandsLockedError,
                BotBannedError,
                DebtLockedError,
                TetEventLockedError,
            ),
        ):
            return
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
