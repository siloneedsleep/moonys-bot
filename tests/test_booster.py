from __future__ import annotations

import asyncio
import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from bot.cogs.booster import Booster
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.adapter import open_repository, record_body
from bot.database.models import (
    BoosterConfig,
    LevelingConfig,
    UserEconomy,
    UserLevelData,
)
from bot.services.booster import (
    boost_status,
    booster_mentions,
    render_template,
    thank_you_card,
)
from bot.ui.booster_v2 import BoosterDashboard, BoosterListView
from bot.ui.v2_factory import extract_v2_text


class BoosterHelpersTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.guild = MagicMock(spec=discord.Guild, id=ALLOWED_GUILD_ID, name="Moonys", icon=None)
        self.guild.name = "Moonys"
        self.guild.premium_subscription_count = 4
        self.guild.premium_tier = 1
        self.guild.premium_subscriber_role = None
        self.guild.owner_id = 10
        self.member = MagicMock(spec=discord.Member, id=20, display_name="Thành viên", bot=False)
        self.member.guild = self.guild
        self.member.mention = "<@20>"
        self.member.display_avatar = SimpleNamespace(url="https://cdn.discordapp.com/a.png")
        self.member.roles = []
        self.member.premium_since = datetime.now(UTC)
        self.cfg = BoosterConfig(ALLOWED_GUILD_ID, enabled=True, reward_mooncoin=500, reward_xp=125)
        self.level_cfg = LevelingConfig(ALLOWED_GUILD_ID)

    async def test_templates_escape_mentions_and_show_status(self) -> None:
        template = "@everyone {user} {username} {server} {boost_count} {boost_tier} {booster_role} {reward_coin} {xp_multiplier} {unknown}"
        text = render_template(template, self.guild, self.member, self.cfg, self.level_cfg)
        self.assertNotIn("@everyone", text)
        self.assertIn("<@20>", text)
        self.assertIn("Moonys 4 1 Booster 500 1.5", text)
        self.assertIn("{unknown}", text)
        self.assertIn("4/7", boost_status(self.guild))
        view = thank_you_card(self.guild, self.member, self.cfg, self.level_cfg)
        self.assertIsInstance(view, discord.ui.LayoutView)
        self.assertIn("500 MoonCoin", extract_v2_text(view))
        self.assertLessEqual(view.total_children_count, 40)
        mentions = booster_mentions(self.member, self.cfg).to_dict()
        self.assertEqual(mentions["users"], [20])
        self.assertNotIn("roles", mentions.get("parse", []))
        self.assertNotIn("everyone", mentions.get("parse", []))
        self.cfg.ping_booster = False
        self.assertNotIn("<@20>", render_template(template, self.guild, self.member, self.cfg, self.level_cfg))
        self.assertNotIn("users", booster_mentions(self.member, self.cfg).to_dict().get("parse", []))

    async def test_tiers_dashboard_and_pagination(self) -> None:
        for count, expected in ((0, "0/2"), (2, "2/7"), (7, "7/14"), (14, "tối đa")):
            self.guild.premium_subscription_count = count
            self.assertIn(expected, boost_status(self.guild))
        bot = SimpleNamespace(db=SimpleNamespace(), is_owner=AsyncMock(return_value=False))
        view = BoosterDashboard(bot, self.guild, 10, self.cfg)
        self.assertLessEqual(view.total_children_count, 40)
        intruder = MagicMock(spec=discord.Interaction)
        intruder.guild = self.guild
        intruder.user = MagicMock(spec=discord.Member, id=21)
        intruder.response.is_done.return_value = False
        intruder.response.send_message = AsyncMock()
        self.assertFalse(await view.interaction_check(intruder))
        self.assertIsInstance(intruder.response.send_message.await_args.kwargs["view"], discord.ui.LayoutView)
        listing = BoosterListView(10, "status", [str(i) for i in range(25)])
        listing.page = 2
        listing.render()
        self.assertIn("24", extract_v2_text(listing))
        self.assertLessEqual(listing.total_children_count, 40)


class BoosterFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        settings = Settings("offline", "m!", "", "test", Path(self.temp.name) / "boost.db", None)
        self.repo = await open_repository(settings)
        self.addAsyncCleanup(self.repo.close)
        self.guild = MagicMock(spec=discord.Guild, id=ALLOWED_GUILD_ID, name="Moonys", icon=None)
        self.guild.name = "Moonys"
        self.guild.premium_subscription_count, self.guild.premium_tier = 3, 1
        self.guild.premium_subscriber_role = None
        self.channel = MagicMock(spec=discord.TextChannel, id=55)
        self.channel.send = AsyncMock(return_value=None)
        self.guild.get_channel.return_value = self.channel
        self.member = MagicMock(spec=discord.Member, id=100, display_name="Người boost", bot=False)
        self.member.guild, self.member.mention, self.member.roles = self.guild, "<@100>", []
        self.member.display_avatar = SimpleNamespace(url="https://cdn.discordapp.com/avatar.png")
        self.member.premium_since = datetime.now(UTC)
        self.member.send = AsyncMock(return_value=None)
        self.bot = SimpleNamespace(db=self.repo, get_cog=lambda _: None)
        self.cog = Booster(self.bot)
        self.cfg = BoosterConfig(ALLOWED_GUILD_ID, enabled=True, channel_id=55, reward_mooncoin=500, reward_xp=125)
        await self.repo.upsert_booster_config(self.cfg)

    async def test_sqlite_config_roundtrip_and_old_schema(self) -> None:
        loaded = await self.repo.get_booster_config(ALLOWED_GUILD_ID)
        self.assertEqual((loaded.enabled, loaded.reward_mooncoin, loaded.channel_id), (True, 500, 55))
        body = json.loads(json.dumps(record_body(loaded)))
        self.assertEqual(BoosterConfig(**body), loaded)
        old = LevelingConfig(guild_id=ALLOWED_GUILD_ID, xp_per_message_min=9)
        self.assertTrue(old.voice_enabled)
        self.assertEqual(old.booster_xp_multiplier, 1.5)
        self.assertEqual(old.xp_per_message_min, 9)

    async def test_dual_events_are_deduplicated_and_bonus_is_atomic(self) -> None:
        before = MagicMock(spec=discord.Member)
        before.premium_since = None
        message = MagicMock(spec=discord.Message, type=discord.MessageType.premium_guild_subscription)
        message.author = self.member
        sync = AsyncMock()
        self.bot.get_cog = lambda _: SimpleNamespace(sync_current_rewards=sync)
        await asyncio.gather(self.cog.on_message(message), self.cog.on_member_update(before, self.member))
        self.assertEqual(sync.await_count, 1)
        wallet = await self.repo.get(UserEconomy, self.guild.id, self.member.id)
        level = await self.repo.get(UserLevelData, self.guild.id, self.member.id)
        self.assertEqual((wallet.balance, wallet.wallet, level.xp, level.level), (500, 500, 125, 1))
        self.assertEqual(self.channel.send.await_count, 1)
        kwargs = self.channel.send.await_args.kwargs
        self.assertIsInstance(kwargs["view"], discord.ui.LayoutView)
        self.assertNotIn("content", kwargs)
        self.assertNotIn("embed", kwargs)
        self.cog._recent[(self.guild.id, self.member.id)] -= 11
        await self.cog.on_message(message)
        self.assertEqual((await self.repo.get(UserEconomy, self.guild.id, self.member.id)).balance, 1000)
        self.assertEqual((await self.repo.get(UserLevelData, self.guild.id, self.member.id)).xp, 250)
        self.assertEqual(self.channel.send.await_count, 2)

    async def test_late_completion_does_not_duplicate_queued_event(self) -> None:
        clock = [1.0]
        self.cog._clock = lambda: clock[0]
        started, release = asyncio.Event(), asyncio.Event()
        async def slow_send(**kwargs):
            started.set()
            await release.wait()
        self.channel.send.side_effect = slow_send
        first = asyncio.create_task(self.cog.handle_boost(self.member))
        await started.wait()
        clock[0] = 2.0
        duplicate = asyncio.create_task(self.cog.handle_boost(self.member))
        await asyncio.sleep(0)
        clock[0] = 50.0
        release.set()
        self.assertEqual(await asyncio.gather(first, duplicate), [True, False])
        self.assertEqual((await self.repo.get(UserEconomy, self.guild.id, self.member.id)).balance, 500)
        self.assertEqual(self.channel.send.await_count, 1)

    async def test_booster_bonus_and_chat_award_do_not_overwrite_each_other(self) -> None:
        from bot.cogs.leveling import Leveling

        leveling = Leveling(self.bot)
        cfg = LevelingConfig(self.guild.id, announce_level_up=False)
        await asyncio.gather(self.cog.handle_boost(self.member), leveling.award(self.member, cfg, 50, now=100))
        data = await self.repo.get(UserLevelData, self.guild.id, self.member.id)
        self.assertEqual((data.xp, data.level, data.total_messages), (200, 1, 1))
        self.assertEqual((await self.repo.get(UserEconomy, self.guild.id, self.member.id)).balance, 500)

    async def test_dashboard_test_does_not_pay_rewards(self) -> None:
        view = BoosterDashboard(self.bot, self.guild, self.member.id, self.cfg)
        interaction = MagicMock(spec=discord.Interaction)
        interaction.user = self.member
        interaction.response.defer = AsyncMock()
        interaction.response.is_done.return_value = True
        interaction.followup.send = AsyncMock()
        await view.send_test(interaction)
        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual((await self.repo.get(UserEconomy, self.guild.id, self.member.id)).balance, 0)
        self.assertEqual((await self.repo.get(UserLevelData, self.guild.id, self.member.id)).xp, 0)

    async def test_disabled_and_closed_dm_are_safe(self) -> None:
        self.cfg.enabled = False
        await self.repo.upsert_booster_config(self.cfg)
        self.assertFalse(await self.cog.handle_boost(self.member))
        self.assertEqual((await self.repo.get(UserEconomy, self.guild.id, self.member.id)).balance, 0)
        self.cfg.enabled, self.cfg.dm_thank_you = True, True
        await self.repo.upsert_booster_config(self.cfg)
        response = SimpleNamespace(status=403, reason="Forbidden")
        self.member.send.side_effect = discord.Forbidden(response, "DM closed")
        self.assertTrue(await self.cog.handle_boost(self.member))
        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual((await self.repo.get(UserEconomy, self.guild.id, self.member.id)).balance, 500)

    async def test_failure_rolls_back_both_rewards(self) -> None:
        original_run = self.repo.mutate
        async def fail_payout(guild, users, operation):
            async def fail(tx):
                await operation(tx)
                raise RuntimeError("database failure")
            return await original_run(guild, users, fail)
        self.repo.mutate = fail_payout
        with self.assertRaises(RuntimeError):
            await self.cog.handle_boost(self.member)
        self.assertEqual((await self.repo.get(UserEconomy, self.guild.id, self.member.id)).balance, 0)
        self.assertEqual((await self.repo.get(UserLevelData, self.guild.id, self.member.id)).xp, 0)
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.cog._recent, {})


if __name__ == "__main__":
    unittest.main()
