from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from bot.config import Settings
from bot.database.adapter import Repository
from bot.utils.command_tree import MoonysTree, sync_guild_commands
from bot.utils.guild_guard import handle_secondary_guild_join
from bot.utils.security_helpers import Locks
from bot.web.oauth_server import OAuthServer


class MoonysSecurityBot(commands.Bot):
    def __init__(self, settings: Settings, db: Repository, locks: Locks) -> None:
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            tree_cls=MoonysTree,
            allowed_mentions=discord.AllowedMentions.none(),
            max_ratelimit_timeout=30.0,
        )
        self.settings = settings
        self.db = db
        self.locks = locks
        self.locks.register_bot_id(settings.security_client_id)
        self.oauth = OAuthServer(self)

    async def sync_target_guild(self) -> tuple[int, list[app_commands.AppCommand]]:
        return await sync_guild_commands(self, self.settings.target_guild_id)

    async def setup_hook(self) -> None:
        self.locks.register_bot_id(self.application_id)
        if self.user is not None:
            self.locks.register_bot_id(self.user.id)
        if str(self.application_id) != self.settings.security_client_id:
            raise ValueError(
                "SECURITY_CLIENT_ID phải thuộc cùng ứng dụng với SECURITY_BOT_TOKEN."
            )
        await self.load_extension("bot.cogs.security_verify")
        await self.sync_target_guild()

    async def on_ready(self) -> None:
        if self.user is not None:
            self.locks.register_bot_id(self.user.id)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await handle_secondary_guild_join(self, guild)
