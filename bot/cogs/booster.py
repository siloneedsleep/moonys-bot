from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.config import ALLOWED_GUILD_ID
from bot.database.adapter import Transaction
from bot.database.models import (
    BoosterConfig,
    LevelingConfig,
    UserEconomy,
    UserLevelData,
)
from bot.services.booster import boost_status, booster_mentions, thank_you_card
from bot.services.leveling import gain_xp
from bot.ui.booster_v2 import BoosterDashboard
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import MoonCog, guild_of, hybrid, is_guild_owner
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang
from bot.utils.security_helpers import Locks

log = logging.getLogger(__name__)
BOOST_TYPES = frozenset({discord.MessageType.premium_guild_subscription, discord.MessageType.premium_guild_tier_1,
                         discord.MessageType.premium_guild_tier_2, discord.MessageType.premium_guild_tier_3})


def booster_group(callback: Callable[..., Any]) -> commands.HybridGroup:
    return commands.hybrid_group(name="booster", invoke_without_command=True, extras={"category": "UTILITY"})(callback)


def booster_command(group: commands.HybridGroup, name: str) -> Callable[..., commands.HybridCommand]:
    return group.command(name=name, extras={"category": "UTILITY"})


class Booster(MoonCog):
    def __init__(self, bot: Any) -> None:
        super().__init__(bot)
        self._locks = Locks()
        self._clock = time.monotonic
        self._recent: dict[tuple[int, int], float] = {}

    async def handle_boost(self, member: discord.Member) -> bool:
        guild = member.guild
        if guild.id != ALLOWED_GUILD_ID or member.bot:
            return False
        key = (guild.id, member.id)
        received_at = self._clock()
        async with self._locks.for_key(key):
            now = received_at
            previous = self._recent.get(key)
            if previous is not None and now - previous < 10:
                return False
            cfg = await self.bot.db.get(BoosterConfig, guild.id)
            if not cfg.enabled:
                return False
            level_cfg = await self.bot.db.get(LevelingConfig, guild.id)
            lang = await guild_lang(self.bot, guild.id)
            async def payout(tx: Transaction) -> tuple[int, int]:
                if cfg.reward_mooncoin > 0:
                    wallet = await tx.get(UserEconomy, guild.id, member.id)
                    wallet.balance += max(0, cfg.reward_mooncoin)
                    await tx.put(wallet)
                user = await tx.get(UserLevelData, guild.id, member.id)
                levels = gain_xp(user, max(0, cfg.reward_xp))
                if cfg.reward_xp > 0:
                    await tx.put(user)
                return levels
            levels = await self.bot.db.mutate(guild.id, (member.id,), payout)
            self._recent[key] = now
            cleanup_time = self._clock()
            self._recent = {item: stamp for item, stamp in self._recent.items() if item == key or cleanup_time - stamp < 600}
            if levels[1] > levels[0]:
                level_cog = self.bot.get_cog("Leveling")
                sync_rewards = getattr(level_cog, "sync_current_rewards", None)
                if callable(sync_rewards):
                    try:
                        await sync_rewards(member, level_cfg)
                    except Exception:
                        log.exception("Could not sync booster level roles for %s", member.id)
            channel = guild.get_channel(cfg.channel_id) if cfg.channel_id else None
            if isinstance(channel, (discord.TextChannel, discord.Thread)):
                try:
                    await ComponentV2Factory.send_v2(channel, thank_you_card(guild, member, cfg, level_cfg, lang=lang),
                                                     allowed_mentions=booster_mentions(member, cfg))
                except (discord.HTTPException, Problem):
                    log.warning("Could not send booster thank-you in guild %s", guild.id)
            if cfg.dm_thank_you:
                try:
                    await ComponentV2Factory.send_v2(member, thank_you_card(guild, member, cfg, level_cfg, ping=False, lang=lang),
                                                     allowed_mentions=discord.AllowedMentions.none())
                except (discord.HTTPException, Problem):
                    log.info("Could not DM booster %s", member.id)
            return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.type in BOOST_TYPES and isinstance(message.author, discord.Member):
            await self.handle_boost(message.author)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if before.premium_since is None and after.premium_since is not None:
            await self.handle_boost(after)

    @booster_group
    @app_commands.guild_only()
    async def booster(self, ctx: commands.Context[Any]) -> None:
        """Cấu hình lời cảm ơn người boost server."""
        await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title="💖 Booster", sections=["Dùng `/booster setup` hoặc `mbooster setup` để cấu hình."]))

    @booster_command(booster, "setup")
    @is_guild_owner()
    async def booster_setup(self, ctx: commands.Context[Any]) -> None:
        """Cấu hình hệ thống cảm ơn booster."""
        guild = guild_of(ctx)
        view = BoosterDashboard(self.bot, guild, ctx.author.id, await self.bot.db.get(BoosterConfig, guild.id))
        await ComponentV2Factory.send_v2(ctx, view, private=True, allowed_mentions=discord.AllowedMentions.none())

    @booster_command(booster, "list")
    async def booster_list(self, ctx: commands.Context[Any]) -> None:
        """Xem danh sách thành viên đang boost server."""
        await self._send_boosters_list(ctx)

    @hybrid("UTILITY", with_app_command=False)
    async def boosters(self, ctx: commands.Context[Any]) -> None:
        """Xem các thành viên đang boost server."""
        await self._send_boosters_list(ctx)

    async def _send_boosters_list(self, ctx: commands.Context[Any]) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        members = sorted(guild.premium_subscribers, key=lambda member: member.premium_since or discord.utils.utcnow())
        lines = [f"**{index}.** {discord.utils.escape_mentions(member.display_name)} · <t:{int(member.premium_since.timestamp())}:R>"
                 for index, member in enumerate(members, 1) if member.premium_since is not None]
        from bot.ui.booster_v2 import BoosterListView
        await ComponentV2Factory.send_v2(ctx, BoosterListView(ctx.author.id, boost_status(guild, lang), lines),
                                         allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: Any) -> None:
    await bot.add_cog(Booster(bot))
