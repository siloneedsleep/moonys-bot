"""Tests for fixed 4M daily give/receive limit and Owner infinite everything."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.gacha import Gacha, build_owner_infinite_gacha_inventory
from bot.config import Settings
from bot.database.models import UserEconomy, UserLevelData
from bot.economy.config import ECON, daily_give_limit
from bot.economy.engine import upgrade_huntbot_trait, validate_and_apply_give
from bot.main import Moonys
from bot.ui.economy_v2 import BalanceV2View
from bot.ui.gacha_v2 import GachaHubView, GachaInventoryView
from bot.ui.v2_factory import extract_v2_text
from bot.utils.discord_io import Problem


class FixedGiveLimitTests(unittest.TestCase):
    def test_fixed_4m_give_and_receive_limit(self) -> None:
        self.assertEqual(ECON.GIVE_DAILY_LIMIT, 4_000_000)
        for lvl in (1, 5, 50, 500):
            self.assertEqual(daily_give_limit(lvl), 4_000_000)

        sender = UserEconomy(1, 10, wallet=10_000_000, balance=10_000_000, level=1)
        receiver = UserEconomy(1, 20, wallet=0, balance=0, level=1)

        sent = validate_and_apply_give(
            sender, receiver, "4m", sender_exempt=False, now=1_750_000_000.0
        )
        self.assertEqual(sent, 4_000_000)
        self.assertEqual(sender.give_sent_today, 4_000_000)
        self.assertEqual(receiver.give_recv_today, 4_000_000)

        with self.assertRaises(Problem) as send_err:
            validate_and_apply_give(
                sender, receiver, "1", sender_exempt=False, now=1_750_000_000.0
            )
        self.assertEqual(send_err.exception.key, "owo.quota")

        # Receiver cap also enforced at 4M even when sender is exempt
        other_sender = UserEconomy(1, 30, wallet=10_000_000, balance=10_000_000)
        with self.assertRaises(Problem) as recv_err:
            validate_and_apply_give(
                other_sender,
                receiver,
                "1",
                sender_exempt=True,
                receiver_exempt=False,
                now=1_750_000_000.0,
            )
        self.assertEqual(recv_err.exception.key, "owo.quota")


class OwnerInfiniteEverythingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        settings = Settings(
            token="test-token",
            prefix="m!",
            sqlite_path=Path(self._tmp.name) / "owner_inf.sqlite3",
            mongo_uri=None,
            database="moonys",
            dev_guild=None,
            owner_id=914831312295165982,
        )
        self.bot = Moonys(settings)
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()

    async def test_owner_has_infinite_gacha_tickets_all_5_tiers_and_items(self) -> None:
        guild_id = 1516046884609720350
        owner_id = 914831312295165982
        guild: Any = MagicMock(spec=discord.Guild, id=guild_id, owner_id=owner_id)
        guild.name = "Moonys"
        owner: Any = MagicMock(
            spec=discord.Member,
            id=owner_id,
            display_name="OwnerBot",
            guild=guild,
        )

        # Owner starts with 0 wallet and 0 DB inventory
        await self.bot.db.save(UserEconomy(id=owner_id, guild_id=guild_id, wallet=0, balance=0))
        cfg = await self.bot.db.get_gacha_config(guild_id)
        inf_items = build_owner_infinite_gacha_inventory(cfg, guild_id, owner_id, [])
        item_ids = {it.item_id for it in inf_items}
        for tier_num in range(1, 6):
            self.assertIn(f"ticket_tier_{tier_num}", item_ids)

        gacha_cog = self.bot.cog(Gacha)
        outcomes, refreshed_cfg, wallet_after, inv_after = await gacha_cog.roll_gacha_for_user(
            guild=guild, user=owner, tier_num=5, pull_count=10
        )
        self.assertEqual(len(outcomes), 10)
        self.assertGreaterEqual(wallet_after.wallet, 0)
        self.assertTrue(any(it.item_id == "ticket_tier_5" for it in inv_after))

        hub_view = GachaHubView(
            gacha_cog,
            guild=guild,
            user=owner,
            config=refreshed_cfg,
            wallet=wallet_after,
            inventory=inv_after,
            selected_tier=5,
            is_owner=True,
        )
        hub_text = extract_v2_text(hub_view)
        self.assertIn("∞", hub_text)

        bag_view = GachaInventoryView(
            gacha_cog,
            guild=guild,
            user=owner,
            items=inv_after,
            wallet=wallet_after,
            is_owner=True,
        )
        bag_text = extract_v2_text(bag_view)
        self.assertIn("ticket_tier_1", bag_text)
        self.assertIn("ticket_tier_5", bag_text)
        self.assertIn("× **`∞`**", bag_text)

        # Owner can generate redeem key for any card without owning it in DB
        key = await gacha_cog.consume_card_and_create_key(
            guild=guild, user=owner, item_id="vnd_10k"
        )
        self.assertTrue(key.is_test_mode)
        self.assertEqual(key.key_type, "vnd")

    async def test_owner_has_infinite_balance_exp_items_and_huntbot_essence(self) -> None:
        guild_id = 1516046884609720350
        owner_id = 914831312295165982
        guild: Any = MagicMock(spec=discord.Guild, id=guild_id, owner_id=owner_id)
        guild.name = "Moonys"
        owner: Any = MagicMock(
            spec=discord.Member,
            id=owner_id,
            display_name="OwnerBot",
            guild=guild,
        )
        wallet = UserEconomy(id=owner_id, guild_id=guild_id, wallet=0, balance=0, essence=0)
        await self.bot.db.save(wallet)
        await self.bot.db.save(UserLevelData(id=owner_id, guild_id=guild_id, xp=0, level=1))

        bal_view = BalanceV2View(
            self.bot, guild, owner, owner_id, wallet, None, is_owner=True, lang="vi"
        )
        bal_text = extract_v2_text(bal_view)
        self.assertIn("∞ MoonCoin", bal_text)
        self.assertIn("Level ∞", bal_text)
        self.assertIn("×∞", bal_text)

        # Owner can upgrade Huntbot trait with 0 essence
        trait, before_lv, after_lv, spent = await self.bot.db.mutate(
            guild_id,
            (owner_id,),
            lambda tx: upgrade_huntbot_trait(
                tx, guild_id, owner_id, "efficiency", 3, infinite_resources=True
            ),
        )
        self.assertEqual((trait, before_lv, after_lv, spent), ("efficiency", 0, 3, 0))


if __name__ == "__main__":
    unittest.main()
