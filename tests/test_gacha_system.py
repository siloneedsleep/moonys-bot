from __future__ import annotations

import asyncio
import json
import pathlib
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.gacha import OWNER_BOT_ID, Gacha
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.adapter import Repository
from bot.database.models import (
    GACHA_REDEEM_KEY_RE,
    GACHA_SAFE_ALPHABET,
    GachaInventoryItem,
    GachaPayoutClaim,
    UserEconomy,
    default_gacha_card_pools,
    default_gacha_tiers,
    generate_gacha_redeem_code,
)
from bot.main import Moonys
from bot.ui.gacha_v2 import GachaPayoutPaidButton
from bot.ui.v2_factory import extract_v2_text
from bot.utils.debt_guard import DebtLockedError, enforce_debt_command_lock
from bot.utils.discord_io import Problem


class _DeterministicRng:
    def __init__(self, uniforms: list[float], ints: list[int] | None = None) -> None:
        self._uniforms = list(uniforms)
        self._ints = list(ints or [0])

    def uniform(self, _a: float, _b: float) -> float:
        return self._uniforms.pop(0) if self._uniforms else 0.0

    def randint(self, a: int, _b: int) -> int:
        return self._ints.pop(0) if self._ints else a


class GachaSystemTests(unittest.IsolatedAsyncioTestCase):
    repo: Repository

    async def asyncSetUp(self) -> None:
        settings = Settings(
            "offline", "m!", "", "moonys", pathlib.Path(":memory:"), None
        )
        self.bot = Moonys(settings)
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.repo = self.bot.db
        self.cog = self.bot.cog(Gacha)

        self.guild_owner_id = 777_888_999_000_111
        self.member_id = 123_456_789_012_345

        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = ALLOWED_GUILD_ID
        self.guild.name = "Moonys Official"
        self.guild.owner_id = self.guild_owner_id

        self.member = MagicMock(spec=discord.Member)
        self.member.id = self.member_id
        self.member.display_name = "MoonPlayer"
        self.member.guild = self.guild

        self.owner_bot = MagicMock(spec=discord.Member)
        self.owner_bot.id = OWNER_BOT_ID
        self.owner_bot.display_name = "PapaOwner"
        self.owner_bot.guild = self.guild

        self.owner_server = MagicMock(spec=discord.Member)
        self.owner_server.id = self.guild_owner_id
        self.owner_server.display_name = "ServerOwner"
        self.owner_server.guild = self.guild

    async def test_slash_budget_command_aliases_and_locale_parity(self) -> None:
        slash_cmds = self.bot.tree.get_commands()
        self.assertLessEqual(len(slash_cmds), 100)
        slash_names = {c.name for c in slash_cmds}
        for required in ("gacha", "inventory", "use", "gachaconfig"):
            self.assertIn(required, slash_names)

        self.assertIs(self.bot.get_command("quay"), self.bot.get_command("gacha"))
        self.assertIs(self.bot.get_command("roll"), self.bot.get_command("gacha"))
        self.assertIs(self.bot.get_command("tui"), self.bot.get_command("inventory"))
        self.assertIs(self.bot.get_command("bag"), self.bot.get_command("inventory"))
        self.assertIs(self.bot.get_command("inv"), self.bot.get_command("inventory"))
        self.assertIs(self.bot.get_command("xai"), self.bot.get_command("use"))
        self.assertIs(self.bot.get_command("dung"), self.bot.get_command("use"))

        vi = json.loads(
            pathlib.Path("bot/locales/vi.json").read_text(encoding="utf-8")
        )
        en = json.loads(
            pathlib.Path("bot/locales/en.json").read_text(encoding="utf-8")
        )
        self.assertEqual(set(vi.keys()), set(en.keys()))

    async def test_five_tier_rates_and_card_pools_sum_to_100(self) -> None:
        tiers = default_gacha_tiers()
        self.assertEqual(len(tiers), 5)
        expected_prices = [50_000, 250_000, 1_000_000, 3_500_000, 10_000_000]
        for spec, expected_price in zip(tiers, expected_prices, strict=True):
            self.assertEqual(spec["price"], expected_price)
            total_w = sum(float(e["weight"]) for e in spec["entries"])
            self.assertAlmostEqual(total_w, 100.0, places=4)

        pools = default_gacha_card_pools()
        for pool_name, items in pools.items():
            total_pw = sum(float(i["weight"]) for i in items)
            self.assertAlmostEqual(
                total_pw, 100.0, places=4, msg=f"Pool {pool_name} != 100%"
            )

    def test_csprng_key_format_excludes_ambiguous_chars(self) -> None:
        for forbidden in ("0", "O", "1", "I", "L"):
            self.assertNotIn(forbidden, GACHA_SAFE_ALPHABET)
        for _ in range(50):
            owo_code = generate_gacha_redeem_code("owo")
            vnd_code = generate_gacha_redeem_code("vnd")
            self.assertTrue(owo_code.startswith("MNY-OWO-"))
            self.assertTrue(vnd_code.startswith("MNY-VND-"))
            self.assertRegex(owo_code, GACHA_REDEEM_KEY_RE)
            self.assertRegex(vnd_code, GACHA_REDEEM_KEY_RE)

    async def test_debt_guard_blocks_indebted_member(self) -> None:
        await self.repo.save(
            UserEconomy(
                guild_id=ALLOWED_GUILD_ID,
                id=self.member_id,
                wallet=-25_000,
                balance=-25_000,
            )
        )
        with self.assertRaises(Problem) as err:
            await self.cog.roll_gacha_for_user(
                guild=self.guild,
                user=self.member,
                tier_num=1,
                pull_count=1,
            )
        self.assertEqual(err.exception.key, "gacha.err_in_debt")

        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild = self.guild
        inter.user = self.member
        inter.command = self.bot.tree.get_command("gacha")
        inter.response = MagicMock()
        inter.response.is_done.return_value = False
        inter.response.send_message = AsyncMock()
        with self.assertRaises(DebtLockedError):
            await enforce_debt_command_lock(inter)

    async def test_vnd_stock_cap_single_decrement_and_zero_stock_fallback(
        self,
    ) -> None:
        cfg = await self.repo.get_gacha_config(ALLOWED_GUILD_ID)
        cfg.vnd_stock_remaining = 1
        await self.repo.upsert_gacha_config(cfg)

        await self.repo.save(
            UserEconomy(
                guild_id=ALLOWED_GUILD_ID,
                id=self.member_id,
                wallet=25_000_000,
                balance=25_000_000,
            )
        )

        # Tier 5 weights: 90 (trash), 5 (owo_vip -> 90..95), 3 (vnd_10k -> 95..98), 2 (miss -> 98..100)
        self.cog.rng = _DeterministicRng([96.0, 96.0])  # type: ignore[assignment]

        # First pull wins the last VND 10k card (stock 1 -> 0)
        outcomes_1, cfg_after_1, wallet_1, _ = await self.cog.roll_gacha_for_user(
            guild=self.guild,
            user=self.member,
            tier_num=5,
            pull_count=1,
        )
        self.assertEqual(outcomes_1[0].item_id, "vnd_10k")
        self.assertFalse(outcomes_1[0].vnd_fallback_triggered)
        self.assertEqual(cfg_after_1.vnd_stock_remaining, 0)
        self.assertEqual(wallet_1.wallet, 15_000_000)

        # Second pull hits 96.0 again with stock == 0 -> automatically falls back to owo_vip!
        outcomes_2, cfg_after_2, wallet_2, inv_2 = await self.cog.roll_gacha_for_user(
            guild=self.guild,
            user=self.member,
            tier_num=5,
            pull_count=1,
        )
        self.assertEqual(outcomes_2[0].item_id, "owo_vip")
        self.assertTrue(outcomes_2[0].vnd_fallback_triggered)
        self.assertEqual(cfg_after_2.vnd_stock_remaining, 0)
        self.assertEqual(wallet_2.wallet, 5_000_000)
        inv_ids = {it.item_id: it.quantity for it in inv_2}
        self.assertEqual(inv_ids.get("vnd_10k"), 1)
        self.assertEqual(inv_ids.get("owo_vip"), 1)

        # Consuming the reserved VND card via muse creates MNY-VND-... key without double-decrementing stock
        key = await self.cog.consume_card_and_create_key(
            guild=self.guild,
            user=self.member,
            item_id="vnd_10k",
        )
        self.assertEqual(key.key_type, "vnd")
        self.assertTrue(key.code.startswith("MNY-VND-"))
        self.assertFalse(key.is_test_mode)
        self.assertEqual((await self.repo.get_gacha_config(ALLOWED_GUILD_ID)).vnd_stock_remaining, 0)

    async def test_owner_infinite_balance_test_mode_protects_stock_and_skips_pings(
        self,
    ) -> None:
        cfg = await self.repo.get_gacha_config(ALLOWED_GUILD_ID)
        cfg.vnd_stock_remaining = 3
        await self.repo.upsert_gacha_config(cfg)

        await self.repo.save(
            UserEconomy(
                guild_id=ALLOWED_GUILD_ID,
                id=OWNER_BOT_ID,
                wallet=0,
                balance=0,
                infinite_balance=True,
            )
        )
        self.cog.rng = _DeterministicRng([96.5])  # type: ignore[assignment]
        outcomes, cfg_after, _, _ = await self.cog.roll_gacha_for_user(
            guild=self.guild,
            user=self.owner_bot,
            tier_num=5,
            pull_count=1,
        )
        self.assertEqual(outcomes[0].item_id, "vnd_10k")
        self.assertEqual(cfg_after.vnd_stock_remaining, 3)

        test_key = await self.cog.consume_card_and_create_key(
            guild=self.guild,
            user=self.owner_bot,
            item_id="vnd_10k",
        )
        self.assertTrue(test_key.is_test_mode)
        self.assertGreater(
            test_key.expires_at,
            datetime.now(UTC) + timedelta(days=6, hours=23),
        )

        # Test-mode payout claim must NOT ping or DM owners
        await self.repo.insert_gacha_payout_claim(
            GachaPayoutClaim(
                claim_id="claim_test_owner_1",
                guild_id=ALLOWED_GUILD_ID,
                user_id=OWNER_BOT_ID,
                username="papa",
                display_name="PapaOwner",
                code=test_key.code,
                key_type="vnd",
                source_tier=5,
                tier_label="Hũ Tối Thượng",
                prize_label="10,000 VND",
                prize_amount=10_000,
                is_test_mode=True,
                payout_status="pending",
                notified_discord=False,
            )
        )
        sent_alerts = await self.cog.process_pending_payout_claims()
        self.assertEqual(sent_alerts, 0)
        stored_claim = await self.repo.get_gacha_payout_claim("claim_test_owner_1")
        assert stored_claim is not None
        self.assertTrue(stored_claim.notified_discord)

    async def test_free_ticket_priority_and_atomic_muse_consumption(self) -> None:
        await self.repo.save(
            UserEconomy(
                guild_id=ALLOWED_GUILD_ID,
                id=self.member_id,
                wallet=0,
                balance=0,
            )
        )
        await self.repo.add_gacha_inventory_item(
            GachaInventoryItem(
                guild_id=ALLOWED_GUILD_ID,
                user_id=self.member_id,
                item_id="ticket_tier_5",
                item_name="🎟️ Vé Quay Bậc 5 Miễn Phí",
                item_type="ticket",
                source_tier=5,
                quantity=1,
            )
        )
        self.cog.rng = _DeterministicRng([92.0])  # type: ignore[assignment]
        outcomes, _, wallet_after, inv_after = await self.cog.roll_gacha_for_user(
            guild=self.guild,
            user=self.member,
            tier_num=5,
            pull_count=1,
        )
        self.assertEqual(outcomes[0].item_id, "owo_vip")
        self.assertEqual(wallet_after.wallet, 0)
        self.assertEqual([i.item_id for i in inv_after], ["owo_vip"])

        # Concurrent muse calls on the single owo_vip card: exactly 1 succeeds, 1 raises Problem
        results = await asyncio.gather(
            self.cog.consume_card_and_create_key(
                guild=self.guild, user=self.member, item_id="owo_vip"
            ),
            self.cog.consume_card_and_create_key(
                guild=self.guild, user=self.member, item_id="owo_vip"
            ),
            return_exceptions=True,
        )
        successes = [r for r in results if not isinstance(r, BaseException)]
        failures = [r for r in results if isinstance(r, Problem)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertEqual(
            await self.repo.list_gacha_inventory(ALLOWED_GUILD_ID, self.member_id),
            [],
        )

    async def test_dual_owner_payout_notification_and_persistent_paid_button(
        self,
    ) -> None:
        log_channel = MagicMock(spec=discord.TextChannel)
        log_channel.id = 555_666_777
        log_channel.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
        self.guild.get_channel.return_value = log_channel

        dm_owner_bot = MagicMock(spec=discord.User)
        dm_owner_bot.id = OWNER_BOT_ID
        dm_owner_bot.send = AsyncMock(return_value=MagicMock(spec=discord.Message))

        dm_owner_srv = MagicMock(spec=discord.User)
        dm_owner_srv.id = self.guild_owner_id
        dm_owner_srv.send = AsyncMock(return_value=MagicMock(spec=discord.Message))

        def _get_guild(gid: int) -> discord.Guild | None:
            return self.guild if gid == ALLOWED_GUILD_ID else None

        def _get_user(uid: int) -> discord.User | None:
            if uid == OWNER_BOT_ID:
                return dm_owner_bot
            if uid == self.guild_owner_id:
                return dm_owner_srv
            return None

        self.bot.get_guild = MagicMock(side_effect=_get_guild)  # type: ignore[method-assign]
        self.bot.get_user = MagicMock(side_effect=_get_user)  # type: ignore[method-assign]

        cfg = await self.repo.get_gacha_config(ALLOWED_GUILD_ID)
        cfg.payout_log_channel_id = log_channel.id
        await self.repo.upsert_gacha_config(cfg)

        await self.repo.insert_gacha_payout_claim(
            GachaPayoutClaim(
                claim_id="claim_real_60k",
                guild_id=ALLOWED_GUILD_ID,
                user_id=self.member_id,
                username="moonplayer",
                display_name="MoonPlayer",
                code="MNY-OWO-ABCDEF",
                key_type="owo",
                source_tier=5,
                tier_label="Hũ Tối Thượng",
                prize_label="60,000 OwO",
                prize_amount=60_000,
                is_test_mode=False,
                payout_status="pending",
                notified_discord=False,
            )
        )

        notified = await self.cog.process_pending_payout_claims()
        self.assertEqual(notified, 1)
        # Polling a second time must return 0 (no duplicate notifications)
        self.assertEqual(await self.cog.process_pending_payout_claims(), 0)

        log_channel.send.assert_awaited_once()
        ch_view = log_channel.send.await_args.kwargs["view"]
        ch_text = extract_v2_text(ch_view)
        self.assertIn(f"<@{OWNER_BOT_ID}>", ch_text)
        self.assertIn(f"<@{self.guild_owner_id}>", ch_text)
        self.assertIn("60,000 OwO", ch_text)
        self.assertIn("MNY-OWO-ABCDEF", ch_text)

        dm_owner_bot.send.assert_awaited_once()
        dm_owner_srv.send.assert_awaited_once()

        # Click persistent [✅ Đánh Dấu Đã Trao] button as Server Owner
        btn = GachaPayoutPaidButton("claim_real_60k")
        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild = self.guild
        inter.user = self.owner_server
        inter.response = MagicMock()
        inter.response.is_done.return_value = False
        inter.response.edit_message = AsyncMock()
        await btn.callback(inter)

        inter.response.edit_message.assert_awaited_once()
        paid_claim = await self.repo.get_gacha_payout_claim("claim_real_60k")
        assert paid_claim is not None
        self.assertEqual(paid_claim.payout_status, "paid")
        self.assertEqual(paid_claim.paid_by, self.guild_owner_id)
        self.assertIsNotNone(paid_claim.paid_at)


if __name__ == "__main__":
    unittest.main()
