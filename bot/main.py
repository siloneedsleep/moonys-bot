from __future__ import annotations

import asyncio
import logging
import pkgutil
from typing import TypeVar, cast

import discord
from discord import app_commands
from discord.ext import commands

import bot.cogs
from bot.config import Settings
from bot.database.adapter import Repository, open_repository
from bot.security_bot import MoonysSecurityBot
from bot.services.ledger import Ledger
from bot.ui.views import (
    GiveawayJoinButton,
    GiveawayListButton,
    IncidentButton,
    RulesAgreeButton,
)
from bot.utils.checks import Handled, command_guard
from bot.utils.command_tree import MoonysTree, sync_guild_commands
from bot.utils.discord_io import Problem, failure
from bot.utils.security_helpers import Locks

C = TypeVar("C", bound=commands.Cog)
log = logging.getLogger(__name__)


COMPACT_PREFIX = "m"


def _prefix_variants(prefix: str) -> tuple[str, ...]:
    bases: list[str] = [prefix, COMPACT_PREFIX]
    variants: list[str] = []
    for base in bases:
        for candidate in (base, base.lower(), base.upper()):
            if candidate and candidate not in variants:
                variants.append(candidate)
    # Match longest prefixes first so "m!" is never shadowed by compact "m".
    variants.sort(key=len, reverse=True)
    return tuple(variants)


class Moonys(commands.Bot):
    db: Repository
    ledger: Ledger

    def cog(self, model: type[C]) -> C:
        cog = self.get_cog(model.__cog_name__)
        if cog is None:
            raise Problem.from_key(
                "errors.module_unavailable", module=model.__cog_name__
            )
        return cast(C, cog)

    def __init__(self, settings: Settings, *, db: Repository | None = None) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        intents.moderation = True
        super().__init__(
            command_prefix=commands.when_mentioned_or(
                *_prefix_variants(settings.prefix)
            ),
            case_insensitive=True,
            strip_after_prefix=True,
            intents=intents,
            help_command=None,
            tree_cls=MoonysTree,
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=True, roles=True, replied_user=True
            ),
            max_ratelimit_timeout=30.0,
        )
        self.settings = settings
        self.locks = Locks()
        self.locks.register_bot_id(settings.security_client_id)
        self._owns_repository = db is None
        self._target_guild_synced = False
        self.security_bot: MoonysSecurityBot | None = None
        if db is not None:
            self.db = db
        self.add_check(command_guard)

    async def sync_target_guild(self) -> tuple[int, list[app_commands.AppCommand]]:
        return await sync_guild_commands(self, self.settings.target_guild_id)

    async def _try_sync_target_guild(self) -> None:
        try:
            await self.sync_target_guild()
            self._target_guild_synced = True
        except (discord.Forbidden, discord.HTTPException) as exc:
            self._target_guild_synced = False
            log.warning(
                "Chưa thể đồng bộ lệnh Slash tới server %s (%s). "
                "Bot vẫn khởi động bình thường và sẽ tự đồng bộ khi được mời vào server.",
                self.settings.target_guild_id,
                exc,
            )

    async def setup_hook(self) -> None:
        self.locks.register_bot_id(self.application_id)
        if self.user is not None:
            self.locks.register_bot_id(self.user.id)
        if self._owns_repository:
            self.db = await open_repository(self.settings)
        self.ledger = Ledger(self.db)
        # The main bot loads feature cogs, including the role copy panel.
        for module in pkgutil.iter_modules(bot.cogs.__path__, "bot.cogs."):
            if not module.ispkg and module.name != "bot.cogs.security_verify":
                await self.load_extension(module.name)
        self.add_dynamic_items(
            IncidentButton, GiveawayJoinButton, GiveawayListButton, RulesAgreeButton
        )
        await self._try_sync_target_guild()

    async def on_ready(self) -> None:
        if self.user is not None:
            self.locks.register_bot_id(self.user.id)
        if (
            not self._target_guild_synced
            and self.get_guild(self.settings.target_guild_id) is not None
        ):
            await self._try_sync_target_guild()
        owner_cog = self.get_cog("Owner")
        if owner_cog is not None and hasattr(owner_cog, "restore_presence"):
            await owner_cog.restore_presence()

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        prefixes = await self.get_prefix(message)
        prefix_tuple = (prefixes,) if isinstance(prefixes, str) else tuple(prefixes)
        if not message.content.startswith(prefix_tuple):
            return
        if message.guild:
            config = await self.db.config(message.guild.id)
            if message.channel.id == config.trap:
                return
        await self.process_commands(message)

    async def on_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        if not isinstance(error, (Handled, commands.CommandNotFound)):
            await failure(ctx, error)

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            if self._owns_repository and hasattr(self, "db"):
                await self.db.close()
                del self.db


async def main() -> None:
    settings = Settings.load()
    if not settings.security_bot_token:
        async with Moonys(settings) as client:
            await client.start(settings.token)
        return

    db = await open_repository(settings)
    try:
        async with (
            Moonys(settings, db=db) as client,
            MoonysSecurityBot(settings, db, client.locks) as security,
        ):
            client.security_bot = security
            tasks = (
                asyncio.create_task(client.start(settings.token)),
                asyncio.create_task(security.start(settings.security_bot_token)),
                asyncio.create_task(security.oauth.run()),
            )
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await db.close()


if __name__ == "__main__":
    discord.utils.setup_logging(level=logging.INFO)
    asyncio.run(main())
