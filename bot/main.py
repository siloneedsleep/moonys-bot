from __future__ import annotations

import asyncio
import logging
import pkgutil
from typing import TypeVar, cast

import discord
from discord import app_commands
from discord.ext import commands

import bot.cogs
from bot.config import DEFAULT_TARGET_GUILD_ID, Settings
from bot.database.adapter import Repository, open_repository
from bot.services.ledger import Ledger
from bot.ui.views import (
    GiveawayJoinButton,
    GiveawayListButton,
    IncidentButton,
    RulesAgreeButton,
)
from bot.utils.checks import Handled, command_guard
from bot.utils.discord_io import Problem, failure
from bot.utils.security_helpers import Locks

C = TypeVar("C", bound=commands.Cog)


class MoonysTree(app_commands.CommandTree):
    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        await failure(interaction, error)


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

    def __init__(self, settings: Settings) -> None:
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
            max_ratelimit_timeout=300,
        )
        self.settings = settings
        self.locks = Locks()
        self.add_check(command_guard)

    async def sync_target_guild(self) -> tuple[int, list[app_commands.AppCommand]]:
        target_guild_id = int(self.settings.dev_guild_id or DEFAULT_TARGET_GUILD_ID)
        target_guild = discord.Object(id=target_guild_id)
        self.tree.copy_global_to(guild=target_guild)
        synced = await self.tree.sync(guild=target_guild)
        # Clear stale Discord-side global commands via HTTP without mutating self.tree in memory.
        if self.application_id:
            await self.http.bulk_upsert_global_commands(self.application_id, [])
        return target_guild_id, synced

    async def setup_hook(self) -> None:
        self.db = await open_repository(self.settings)
        self.ledger = Ledger(self.db)
        for module in pkgutil.iter_modules(bot.cogs.__path__, "bot.cogs."):
            if not module.ispkg:
                await self.load_extension(module.name)
        self.add_dynamic_items(
            IncidentButton, GiveawayJoinButton, GiveawayListButton, RulesAgreeButton
        )
        await self.sync_target_guild()

    async def on_ready(self) -> None:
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
            if hasattr(self, "db"):
                await self.db.close()
                del self.db


async def main() -> None:
    settings = Settings.load()
    async with Moonys(settings) as client:
        await client.start(settings.token)


if __name__ == "__main__":
    discord.utils.setup_logging(level=logging.INFO)
    asyncio.run(main())
