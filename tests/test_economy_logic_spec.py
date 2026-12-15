"""Mandatory 24-case OwO-standard Economy acceptance test suite (LogicEconomy_Moonys.md §11)."""

from __future__ import annotations

import math
import random
import unittest
from datetime import UTC, datetime
from pathlib import Path
from string import Formatter
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.adapter import open_repository
from bot.database.models import (
    CoupleData,
    DailyQuestProgress,
    HuntbotState,
    LotteryRound,
    UserEconomy,
    UserZooData,
)
from bot.economy.config import (
    ECON,
    huntbot_cost_per_animal,
    huntbot_max_animals,
    huntbot_max_hours,
    huntbot_rate_per_hour,
    huntbot_upgrade_cost,
    vn_date_str,
    xp_needed_for_level,
)
from bot.economy.engine import (
    claim_daily,
    gain_chat_xp,
    manual_hunt,
    parse_amount,
    parse_give_arguments,
    process_say_trigger,
    record_daily_action,
    start_or_claim_huntbot,
    transfer_give,
)
from bot.main import Moonys
from bot.ui.v2_factory import extract_v2_text
from bot.utils.checks import Handled, command_guard
from bot.utils.discord_io import Problem
from bot.utils.i18n import load_locale


class LogicEconomySpecTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test_spec",
                Path(":memory:"),
                None,
                owner_id=1234,
            )
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(return_value=False)
        self.bot._connection.user = MagicMock(id=500)

        # 2026-06-01 08:00:00 UTC+7 (01:00:00 UTC)
        self.now = float(datetime(2026, 6, 1, 1, 0, 0, tzinfo=UTC).timestamp())
        self.bot.ledger.clock = lambda: self.now

        self.guild = MagicMock(spec=discord.Guild, id=ALLOWED_GUILD_ID, owner_id=909)
        self.guild.name = "Moonys Spec Guild"
        self.guild.icon = None
        self.guild.channels = []
        self.guild.roles = []
        self.guild.get_channel.return_value = None

        self.channel = MagicMock(spec=discord.TextChannel, id=201)
        self.channel.guild = self.guild
        self.channel.mention = "<#201>"
        self.channel.permissions_for.return_value = discord.Permissions(
            view_channel=True, send_messages=True
        )
        self.guild.channels = [self.channel]

        self.member = self._make_member(101)
        self.partner = self._make_member(102)
        self.server_owner = self._make_member(909)
        self.bot_owner = self._make_member(1234)
        self.guild.get_member.side_effect = lambda uid: {
            101: self.member,
            102: self.partner,
            909: self.server_owner,
            1234: self.bot_owner,
        }.get(uid)

    def _make_member(
        self,
        uid: int,
        *,
        booster: bool = False,
        admin: bool = False,
    ) -> MagicMock:
        m = MagicMock(spec=discord.Member, id=uid, bot=False, mention=f"<@{uid}>")
        m.display_name = f"User{uid}"
        m.guild = self.guild
        m.roles = []
        m.premium_since = datetime(2026, 1, 1, tzinfo=UTC) if booster else None
        m.guild_permissions = (
            discord.Permissions(administrator=True)
            if admin
            else discord.Permissions.none()
        )
        m.display_avatar = MagicMock()
        m.display_avatar.url = "https://cdn.discordapp.com/embed/avatars/0.png"
        return m

    def _ctx(
        self, author: discord.Member | None = None, channel: MagicMock | None = None
    ) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = channel or self.channel
        ctx.author = author or self.member
        ctx.interaction = None
        ctx.message = MagicMock(spec=discord.Message, attachments=[])
        ctx.message.delete = AsyncMock()
        sent = MagicMock(spec=discord.Message)
        sent.edit = AsyncMock()
        ctx.send = AsyncMock(return_value=sent)
        return ctx

    # 1. Lên level 14 -> +70.000 MoonCoin, +14 Lootbox, +14 Weapon Crate, có dòng ledger
    async def test_01_level_up_to_14_rewards_and_ledger(self) -> None:
        need_13 = xp_needed_for_level(13)
        await self.bot.db.save(
            UserEconomy(
                self.guild.id,
                101,
                level=13,
                xp=need_13 - 5,
                xp_day_vn=vn_date_str(self.now),
                xp_today=100,
            )
        )
        rng = random.Random(42)
        outcome = await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: gain_chat_xp(
                tx, self.guild.id, 101, "xin chào mọi người", now=self.now, rng=rng
            ),
        )
        assert outcome is not None
        self.assertEqual(outcome.new_level, 14)
        user = await self.bot.db.get(UserEconomy, self.guild.id, 101)
        self.assertEqual(user.wallet, 70_000)
        self.assertEqual(user.lootboxes, 14)
        self.assertEqual(user.weapon_crates, 14)
        ledger = await self.bot.db.list_user_ledger(self.guild.id, 101)
        self.assertTrue(
            any(e.reason == "level_up" and e.delta == 70_000 for e in ledger)
        )

    # 2. Lên level 20 -> +100.000 MoonCoin, +20 Lootbox, +20 Weapon Crate
    async def test_02_level_up_to_20_rewards(self) -> None:
        need_19 = xp_needed_for_level(19)
        await self.bot.db.save(
            UserEconomy(
                self.guild.id,
                101,
                level=19,
                xp=need_19 - 5,
                xp_day_vn=vn_date_str(self.now),
                xp_today=100,
            )
        )
        outcome = await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: gain_chat_xp(
                tx,
                self.guild.id,
                101,
                "chúc buổi sáng tốt lành",
                now=self.now,
                rng=random.Random(7),
            ),
        )
        assert outcome is not None
        self.assertEqual(outcome.new_level, 20)
        user = await self.bot.db.get(UserEconomy, self.guild.id, 101)
        self.assertEqual(user.wallet, 100_000)
        self.assertEqual(user.lootboxes, 20)
        self.assertEqual(user.weapon_crates, 20)

    # 3. Hai tin nhắn chat cách nhau < 60s -> chỉ tin đầu nhận XP
    async def test_03_chat_xp_cooldown_60s(self) -> None:
        rng = random.Random(1)
        first = await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: gain_chat_xp(
                tx, self.guild.id, 101, "tin nhắn một", now=self.now, rng=rng
            ),
        )
        assert first is not None
        self.assertTrue(510 <= first.xp_added <= 515)
        second = await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: gain_chat_xp(
                tx, self.guild.id, 101, "tin nhắn hai", now=self.now + 59, rng=rng
            ),
        )
        self.assertIsNone(second)
        third = await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: gain_chat_xp(
                tx, self.guild.id, 101, "tin nhắn ba", now=self.now + 60, rng=rng
            ),
        )
        assert third is not None
        self.assertTrue(10 <= third.xp_added <= 15)

    # 4. Gửi tin nhắn là lệnh bot (m!hunt, mbal) -> không tăng Profile XP
    async def test_04_bot_commands_do_not_grant_profile_xp(self) -> None:
        rng = random.Random(3)
        for text in ("m!hunt", "mbal", "/daily", "m!bal", "mcf 100"):
            res = await self.bot.db.mutate(
                self.guild.id,
                (101,),
                lambda tx, c=text: gain_chat_xp(
                    tx, self.guild.id, 101, c, now=self.now, rng=rng
                ),
            )
            self.assertIsNone(res)
        user = await self.bot.db.get(UserEconomy, self.guild.id, 101)
        self.assertEqual((user.level, user.xp, user.xp_today), (1, 0, 0))

    # 5. Tin nhắn đầu tiên trong ngày VN (UTC+7) -> tự động cộng +500 XP bên trong engine
    async def test_05_first_message_of_vn_day_auto_500_xp(self) -> None:
        outcome = await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: gain_chat_xp(
                tx,
                self.guild.id,
                101,
                "chào ngày mới",
                now=self.now,
                rng=random.Random(9),
            ),
        )
        assert outcome is not None
        self.assertTrue(outcome.is_first_message_today)
        self.assertGreaterEqual(outcome.xp_added, 510)
        self.assertLessEqual(outcome.xp_added, 515)

    # 6. Đang có 3.595 XP trong ngày và nhận thêm tin chat -> cộng tối đa +5 XP, xp_today == 3.600
    async def test_06_daily_xp_hard_cap_3600(self) -> None:
        today = vn_date_str(self.now)
        await self.bot.db.save(
            UserEconomy(
                self.guild.id, 101, xp_day_vn=today, xp_today=3_595, last_xp_at=0.0
            )
        )
        outcome = await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: gain_chat_xp(
                tx,
                self.guild.id,
                101,
                "tin nhắn sát trần",
                now=self.now,
                rng=random.Random(5),
            ),
        )
        assert outcome is not None
        self.assertEqual(outcome.xp_added, 5)
        user = await self.bot.db.get(UserEconomy, self.guild.id, 101)
        self.assertEqual(user.xp_today, 3_600)

        capped = await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: gain_chat_xp(
                tx,
                self.guild.id,
                101,
                "tin nhắn vượt trần",
                now=self.now + 120,
                rng=random.Random(5),
            ),
        )
        self.assertIsNone(capped)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 101)).xp_today, 3_600
        )

    # 7. Gõ moonys/owo/uwu 2 lần trong 10s -> lần 1 +2 MoonCoin, lần 2 bị bỏ qua
    async def test_07_say_trigger_moonys_owo_uwu_cooldown_10s(self) -> None:
        rng = random.Random(11)
        r1 = await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: process_say_trigger(
                tx, self.guild.id, 101, "hello moonys uwu", now=self.now, rng=rng
            ),
        )
        self.assertEqual(r1, 2)
        r2 = await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: process_say_trigger(
                tx, self.guild.id, 101, "owo again", now=self.now + 5, rng=rng
            ),
        )
        self.assertIsNone(r2)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 101)).wallet, 2
        )

    # 8. /daily 2 lần trong cùng ngày VN (UTC+7) -> lần 2 từ chối và báo <t:next_midnight_vn:R>
    async def test_08_daily_twice_same_vn_day_rejected_with_relative_ts(self) -> None:
        econ = self.bot.get_cog("Economy")
        ctx = self._ctx()
        await econ.daily.callback(econ, ctx)
        with self.assertRaises(Problem) as err:
            await econ.daily.callback(econ, ctx)
        rendered = err.exception.render("vi")
        self.assertIn("<t:", rendered)
        self.assertIn(":R>", rendered)

    # 9. /daily thành công (member thường vs Booster) -> base + streak + 100 XP + 1 hộp; Booster ×2
    async def test_09_daily_regular_vs_server_booster_and_couple_bonus(self) -> None:
        econ = self.bot.get_cog("Economy")
        await econ.daily.callback(econ, self._ctx(self.member))
        reg = await self.bot.db.get(UserEconomy, self.guild.id, 101)
        self.assertEqual(reg.wallet, ECON.DAILY_BASE)
        self.assertEqual(reg.xp_today, ECON.DAILY_XP)
        self.assertEqual(reg.lootboxes + reg.weapon_crates, 1)

        booster_member = self._make_member(102, booster=True)
        await econ.daily.callback(econ, self._ctx(booster_member))
        bst = await self.bot.db.get(UserEconomy, self.guild.id, 102)
        self.assertEqual(bst.wallet, ECON.DAILY_BASE * 2)
        self.assertEqual(bst.xp_today, ECON.DAILY_XP)
        self.assertEqual(bst.lootboxes + bst.weapon_crates, 1)

        # Married couple daily sync bonus on next day
        await self.bot.db.save(CoupleData(self.guild.id, 777, partners=[101, 102]))
        reg.couple = 777
        bst.couple = 777
        await self.bot.db.save(reg)
        await self.bot.db.save(bst)
        self.now += 86_400
        await econ.daily.callback(econ, self._ctx(self.member))
        before_partner = (await self.bot.db.get(UserEconomy, self.guild.id, 102)).wallet
        out = await self.bot.db.mutate(
            self.guild.id,
            (102,),
            lambda tx: claim_daily(
                tx,
                self.guild.id,
                102,
                now=self.now,
                rng=random.Random(2),
                is_booster=True,
            ),
        )
        self.assertEqual(out.couple_daily_bonus, ECON.MARRIAGE_DAILY_BONUS)
        self.assertEqual(
            out.total_coins,
            (ECON.DAILY_BASE + ECON.DAILY_STREAK_STEP) * 2 + ECON.MARRIAGE_DAILY_BONUS,
        )
        after_partner = await self.bot.db.get(UserEconomy, self.guild.id, 102)
        self.assertEqual(
            after_partner.wallet - before_partner,
            out.total_coins + out.xp_outcome.coins_rewarded,
        )

    # 10. /daily liên tiếp qua mốc 00:00 UTC+7 -> streak +1; bỏ lỡ 1 ngày VN reset về 1
    async def test_10_daily_streak_across_vn_midnight_and_miss_reset(self) -> None:
        # 23:59:58 UTC+7 = 16:59:58 UTC
        self.now = float(datetime(2026, 6, 2, 16, 59, 58, tzinfo=UTC).timestamp())
        econ = self.bot.get_cog("Economy")
        await econ.daily.callback(econ, self._ctx())
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 101)).daily_streak, 1
        )
        # 00:00:01 UTC+7 (3 seconds later!)
        self.now += 3
        await econ.daily.callback(econ, self._ctx())
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 101)).daily_streak, 2
        )
        # Skip 1 full VN day (advance 2 days)
        self.now += 2 * 86_400
        await econ.daily.callback(econ, self._ctx())
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 101)).daily_streak, 1
        )

    # 11. /sell & /sacrifice thú đang locked=True -> bị chặn hoàn toàn
    async def test_11_locked_animals_blocked_from_sell_and_sacrifice(self) -> None:
        animals = self.bot.get_cog("Animals")
        await self.bot.db.save(UserEconomy(self.guild.id, 101, wallet=100))
        await self.bot.db.save(UserZooData(self.guild.id, 101, animals={"owl": 2}))
        ctx = self._ctx()
        await animals.lock.callback(animals, ctx, "owl")

        await animals.zoo.callback(animals, ctx)
        self.assertIn("🔒", extract_v2_text(ctx.send.await_args.kwargs["view"]))

        ledger_before = await self.bot.db.list_user_ledger(self.guild.id, 101)
        with self.assertRaises(Problem):
            await animals.sell.callback(animals, ctx, "owl", "all")
        with self.assertRaises(Problem):
            await animals.sacrifice.callback(animals, ctx, "owl", "all")

        zoo = await self.bot.db.get(UserZooData, self.guild.id, 101)
        user = await self.bot.db.get(UserEconomy, self.guild.id, 101)
        self.assertEqual(zoo.animals["owl"], 2)
        self.assertEqual((user.wallet, user.essence), (100, 0))
        self.assertEqual(
            await self.bot.db.list_user_ledger(self.guild.id, 101), ledger_before
        )

        await animals.unlock.callback(animals, ctx, "owl")
        await animals.sell.callback(animals, ctx, "owl", "1")
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 101)).wallet, 15_100
        )

    # 12. /give vượt số dư hoặc tự chuyển cho mình -> báo lỗi, không đổi số dư hay ledger
    async def test_12_give_insufficient_or_self_rejected(self) -> None:
        econ = self.bot.get_cog("Economy")
        await self.bot.db.save(UserEconomy(self.guild.id, 101, wallet=500))
        ledger_before = await self.bot.db.list_user_ledger(self.guild.id, 101)

        with self.assertRaises(Problem):
            await econ.give.callback(econ, self._ctx(self.member), self.member, "100")
        with self.assertRaises(Problem):
            await econ.give.callback(
                econ, self._ctx(self.member), self.partner, "1000"
            )

        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 101)).wallet, 500
        )
        self.assertEqual(
            await self.bot.db.list_user_ledger(self.guild.id, 101), ledger_before
        )

    # 13. /give vượt hạn mức ngày (member thường vs Owner Server / Owner BOT)
    async def test_13_give_daily_quota_regular_vs_owner_server_and_owner_bot(
        self,
    ) -> None:
        await self.bot.db.save(UserEconomy(self.guild.id, 101, wallet=200_000, level=1))
        await self.bot.db.save(UserEconomy(self.guild.id, 909, wallet=500_000, level=1))
        await self.bot.db.save(
            UserEconomy(self.guild.id, 1234, wallet=500_000, level=1)
        )

        # Regular member capped at max(50_000, 1 * 25_000) = 50_000
        with self.assertRaises(Problem):
            await self.bot.db.mutate(
                self.guild.id,
                (101, 102),
                lambda tx: transfer_give(
                    tx,
                    self.guild.id,
                    101,
                    102,
                    60_000,
                    sender_exempt=False,
                    receiver_exempt=True,
                    now=self.now,
                ),
            )

        # Server Owner (909) & Bot Owner (1234) bypass daily limit completely
        for owner_member in (self.server_owner, self.bot_owner):
            econ = self.bot.get_cog("Economy")
            ctx = self._ctx(owner_member)
            await econ.give.callback(econ, ctx, self.bot_owner if owner_member.id == 909 else self.server_owner, "200k")
            view = ctx.send.await_args.kwargs["view"]
            inter = MagicMock(spec=discord.Interaction)
            inter.user = owner_member
            inter.channel = self.channel
            inter.message = None
            inter.response.is_done.return_value = True
            inter.edit_original_response = AsyncMock()
            await view.decide(inter, True)
            self.assertIn("Đã chuyển", extract_v2_text(view))

    # 14. Parser parse_amount & thứ tự tham số mgive (@user 5k và 5k @user)
    async def test_14_parse_amount_and_give_both_parameter_orders(self) -> None:
        self.assertEqual(parse_amount("10k", 100_000), 10_000)
        self.assertEqual(parse_amount("1.5m", 5_000_000), 1_500_000)
        self.assertEqual(parse_amount("all", 80_000), 80_000)
        self.assertEqual(parse_amount("half", 80_000), 40_000)
        self.assertEqual(parse_give_arguments("<@102>", "5k"), ("<@102>", "5k"))
        self.assertEqual(parse_give_arguments("5k", "<@102>"), ("<@102>", "5k"))

        target_18 = self._make_member(123456789012345678)
        self.guild.get_member.side_effect = lambda uid: {
            101: self.member,
            102: self.partner,
            123456789012345678: target_18,
            909: self.server_owner,
            1234: self.bot_owner,
        }.get(uid)
        await self.bot.db.save(UserEconomy(self.guild.id, 101, wallet=50_000))
        for raw_msg in (
            "mgive <@123456789012345678> 5k",
            "mgive 5k <@123456789012345678>",
        ):
            msg = MagicMock(spec=discord.Message)
            msg.content = raw_msg
            msg.author = self.member
            msg.guild = self.guild
            msg.channel = self.channel
            msg.attachments = []
            ctx = await self.bot.get_context(msg)
            ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
            await ctx.command._parse_arguments(ctx)
            self.assertEqual(ctx.args[2], target_18)
            self.assertEqual(ctx.args[3], "5k")

    # 15. /hunt thường -> trừ 5 MoonCoin; rơi Lootbox 5%, không vượt quá 3 hộp/ngày VN
    async def test_15_manual_hunt_cost_and_lootbox_daily_cap_3(self) -> None:
        await self.bot.db.save(UserEconomy(self.guild.id, 101, wallet=500))
        lucky_rng = MagicMock(spec=random.Random)
        lucky_rng.choices.return_value = ["sheep"]
        lucky_rng.random.return_value = 0.01  # < 0.05 always triggers drop until capped

        for _ in range(6):
            self.now += 6
            hunt_out = await self.bot.db.mutate(
                self.guild.id,
                (101,),
                lambda tx: manual_hunt(
                    tx, self.guild.id, 101, now=self.now, rng=lucky_rng
                ),
            )
            self.assertEqual(hunt_out.cost_paid, 5)
            user = await self.bot.db.get(UserEconomy, self.guild.id, 101)
            self.assertLessEqual(user.lootboxes, 3)

        ledger = await self.bot.db.list_user_ledger(self.guild.id, 101)
        hunt_debits = [e.delta for e in ledger if e.reason == "hunt_cost"]
        self.assertEqual(hunt_debits, [-5] * 6)

        final_user = await self.bot.db.get(UserEconomy, self.guild.id, 101)
        self.assertEqual(final_user.lootboxes, 3)
        self.assertEqual(final_user.hunt_boxes_today, 3)

    # 16. /dismantle vũ khí -> nhận Weapon Shards, không nhận MoonCoin/Essence; chặn nếu đang trang bị
    async def test_16_dismantle_weapon_grants_shards_only_and_blocks_equipped(
        self,
    ) -> None:
        animals = self.bot.get_cog("Animals")
        await self.bot.db.save(UserEconomy(self.guild.id, 101, wallet=200, essence=10))
        await self.bot.db.save(
            UserZooData(
                self.guild.id,
                101,
                animals={"wolf": 1},
                team=["wolf"],
                weapons={"1": 12, "2": 9},
                equipped={"wolf": "1"},
            )
        )
        ctx = self._ctx()
        with self.assertRaises(Problem):
            await animals.dismantle.callback(animals, ctx, "1")

        await animals.dismantle.callback(animals, ctx, "2")
        user = await self.bot.db.get(UserEconomy, self.guild.id, 101)
        self.assertGreater(user.weapon_shards, 0)
        self.assertEqual(user.wallet, 200)
        self.assertEqual(user.essence, 10)

    # 17. Huntbot Cost lv 0 vs lv 5 -> 10 vs 5 MoonCoin/con; phiên max 24h × 240/h = 5.760 con
    async def test_17_huntbot_cost_lv0_vs_lv5_and_max_5760_run(self) -> None:
        self.assertEqual(huntbot_cost_per_animal(0), 10)
        self.assertEqual(huntbot_cost_per_animal(5), 5)
        self.assertEqual(huntbot_rate_per_hour(215), 240)
        self.assertEqual(huntbot_max_hours(235), 24.0)
        self.assertEqual(huntbot_max_animals(215, 235), 5_760)

        await self.bot.db.save(UserEconomy(self.guild.id, 101, wallet=100_000))
        await self.bot.db.save(
            HuntbotState(self.guild.id, 101, efficiency=215, duration=235, cost=5)
        )
        started = await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: start_or_claim_huntbot(
                tx,
                self.guild.id,
                101,
                "all",
                now=self.now,
                rng=random.Random(8),
            ),
        )
        self.assertEqual(started["status"], "started")
        self.assertEqual(started["animals"], 5_760)
        self.assertEqual(started["cost_paid"], 5_760 * 5)

    # 18. Công thức nâng cấp Huntbot 6 trait khớp chính xác [WIKI-EXT] tại các mốc biên
    def test_18_huntbot_all_6_traits_wiki_ext_formulas(self) -> None:
        self.assertEqual(huntbot_upgrade_cost("efficiency", 0), 10)
        self.assertEqual(
            huntbot_upgrade_cost("efficiency", 214), math.floor(10 * (215**1.748))
        )
        self.assertEqual(huntbot_upgrade_cost("efficiency", 215), 0)

        self.assertEqual(huntbot_upgrade_cost("duration", 0), 10)
        self.assertEqual(
            huntbot_upgrade_cost("duration", 234), math.floor(10 * (235**1.700))
        )
        self.assertEqual(huntbot_upgrade_cost("duration", 235), 0)

        self.assertEqual(huntbot_upgrade_cost("cost", 0), 1_000)
        self.assertEqual(
            huntbot_upgrade_cost("cost", 4), math.floor(1000 * (5**3.4))
        )
        self.assertEqual(huntbot_upgrade_cost("cost", 5), 0)

        self.assertEqual(
            huntbot_upgrade_cost("gain", 199), math.floor(10 * (200**1.800))
        )
        self.assertEqual(huntbot_upgrade_cost("gain", 200), 0)

        self.assertEqual(
            huntbot_upgrade_cost("experience", 199), math.floor(10 * (200**1.800))
        )
        self.assertEqual(huntbot_upgrade_cost("experience", 200), 0)

        self.assertEqual(huntbot_upgrade_cost("radar", 0), 50)
        self.assertEqual(
            huntbot_upgrade_cost("radar", 998), math.floor(50 * (999**2.500))
        )
        self.assertEqual(huntbot_upgrade_cost("radar", 999), 0)

    # 19. Hoàn thành /checklist ngày -> cộng +1.000 MoonCoin + 1 Lootbox/Crate đúng 1 lần/ngày VN
    async def test_19_checklist_completion_bonus_once_per_vn_day(self) -> None:
        rng = random.Random(21)

        async def finish_all(tx):
            user = await tx.get(UserEconomy, self.guild.id, 101)
            prog = await tx.get(DailyQuestProgress, self.guild.id, 101)
            for act in ("daily", "say", "hunt", "cookie"):
                await record_daily_action(tx, user, prog, act, now=self.now, rng=rng)
            for task in prog.tasks:
                await record_daily_action(
                    tx,
                    user,
                    prog,
                    str(task["key"]),
                    amount=int(task["target"]),
                    now=self.now,
                    rng=rng,
                )
            await tx.put(prog)
            await tx.put(user)

        await self.bot.db.mutate(self.guild.id, (101,), finish_all)
        user_after = await self.bot.db.get(UserEconomy, self.guild.id, 101)
        boxes_after = user_after.lootboxes + user_after.weapon_crates
        ledger = await self.bot.db.list_user_ledger(self.guild.id, 101)
        checklist_rows = [e for e in ledger if e.reason == "checklist_bonus"]
        self.assertEqual(len(checklist_rows), 1)
        self.assertEqual(checklist_rows[0].delta, 1_000)
        self.assertGreaterEqual(boxes_after, 1)

        # Calling /checklist again same VN day does NOT double-award
        prog_cog = self.bot.get_cog("Progression")
        await prog_cog.checklist.callback(prog_cog, self._ctx())
        ledger_again = [
            e
            for e in await self.bot.db.list_user_ledger(self.guild.id, 101)
            if e.reason == "checklist_bonus"
        ]
        self.assertEqual(len(ledger_again), 1)

    # 20. /coinflip (mcf) -> chấp nhận 50..100.000, mặc định heads, xác suất 42%, thắng nhận 1.95x
    async def test_20_coinflip_50_to_100k_default_heads_195x_payout(self) -> None:
        econ = self.bot.get_cog("Economy")
        await self.bot.db.save(UserEconomy(self.guild.id, 101, wallet=100))
        ctx = self._ctx()
        with self.assertRaises(Problem):
            await econ.coinflip.callback(econ, ctx, "49")
        with patch("bot.cogs.economy.asyncio.sleep", AsyncMock()), patch.object(
            self.bot.ledger.random, "randrange", return_value=10
        ):
            # Minimum 50 MoonCoin and omitted side defaults to "heads" -> wins 1.95x (97 MC)!
            await econ.coinflip.callback(econ, ctx, "50")
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 101)).wallet, 147
        )

        self.now += 6
        await self.bot.db.save(UserEconomy(self.guild.id, 101, wallet=300_000))
        with self.assertRaises(Problem):
            await econ.coinflip.callback(econ, ctx, "100001")

    # 21. /lottery (mlot) -> trần 100.000/user/phiên, lưu DB bền vững qua restart
    async def test_21_lottery_100k_cap_and_restart_persistence(self) -> None:
        gambling = self.bot.get_cog("Gambling")
        orig_db, orig_repo = self.bot.db, self.bot.ledger.repo
        try:
            with TemporaryDirectory() as tmp:
                settings = Settings(
                    "offline", "m!", "", "test", Path(tmp, "spec_lot.sqlite3"), None
                )
                repo = await open_repository(settings)
                try:
                    self.bot.db = repo
                    self.bot.ledger.repo = repo
                    await repo.save(UserEconomy(self.guild.id, 101, wallet=500_000))
                    await gambling.lottery.callback(gambling, self._ctx(), "60k")
                    self.now += 6
                    await gambling.lottery.callback(gambling, self._ctx(), "all")
                    self.now += 6
                    with self.assertRaises(Problem):
                        await gambling.lottery.callback(gambling, self._ctx(), "50")
                finally:
                    await repo.close()

                reopened = await open_repository(settings)
                try:
                    self.bot.db = reopened
                    self.bot.ledger.repo = reopened
                    round_data = await reopened.get(LotteryRound, self.guild.id)
                    self.assertEqual(round_data.entries, {"101": 100_000})
                    self.assertEqual(round_data.total_pool, 100_000)
                finally:
                    await reopened.close()
        finally:
            self.bot.db = orig_db
            self.bot.ledger.repo = orig_repo

    # 22. Kênh nằm trong Economy Blacklist -> chặn cả Slash và Prefix (miễn trừ Owner & Admin)
    async def test_22_economy_channel_blacklist_blocks_slash_and_prefix_with_owner_exemption(
        self,
    ) -> None:
        await self.bot.db.configure(
            self.guild.id, mode="BLACKLIST", channels=[self.channel.id]
        )

        # Prefix blocked for regular member
        p_ctx = self._ctx(self.member)
        p_ctx.command = self.bot.get_command("bal")
        with self.assertRaises(Handled):
            await command_guard(p_ctx)

        # Slash blocked via MoonysTree.interaction_check on /fun quest (non-hybrid app command)
        fun_cmd = self.bot.tree.get_command("fun").get_command("quest")  # type: ignore[union-attr]
        inter = MagicMock(spec=discord.Interaction)
        inter.guild_id = self.guild.id
        inter.guild = self.guild
        inter.channel = self.channel
        inter.user = self.member
        inter.client = self.bot
        inter.command = fun_cmd
        inter.response.is_done.return_value = False
        inter.response.send_message = AsyncMock()
        self.assertFalse(await self.bot.tree.interaction_check(inter))

        # Server Owner, Bot Owner, and Administrator pass restriction
        admin_member = self._make_member(105, admin=True)
        for exempt_user in (self.server_owner, self.bot_owner, admin_member):
            ok_ctx = self._ctx(exempt_user)
            ok_ctx.command = self.bot.get_command("bal")
            self.assertTrue(await command_guard(ok_ctx))

    # 23. Bất biến kế toán Ledger -> mọi biến động MoonCoin đều có dòng ledger; sum(ledger) == wallet + bank
    async def test_23_ledger_accounting_invariant_sum_equals_wallet_plus_bank(
        self,
    ) -> None:
        econ = self.bot.get_cog("Economy")
        animals = self.bot.get_cog("Animals")
        ctx = self._ctx(self.member)

        # 1) Daily
        await econ.daily.callback(econ, ctx)
        # 2) Say trigger (+2)
        await self.bot.db.mutate(
            self.guild.id,
            (101,),
            lambda tx: process_say_trigger(
                tx,
                self.guild.id,
                101,
                "moonys rocks",
                now=self.now,
                rng=random.Random(1),
            ),
        )
        # 3) Hunt (-5) & Sell animal
        await econ.hunt.callback(econ, ctx)
        await animals.sell.callback(animals, ctx, "all", "all")
        # 4) Deposit & Withdraw
        await econ.deposit.callback(econ, ctx, "100")
        await econ.withdraw.callback(econ, ctx, "40")
        # 5) Buy item in shop
        await econ.buy.callback(econ, ctx, "shield")
        # 6) Coinflip
        with patch("bot.cogs.economy.asyncio.sleep", AsyncMock()), patch.object(
            self.bot.ledger.random, "randrange", return_value=10
        ):
            await econ.coinflip.callback(econ, ctx, "50", "heads")
        # 7) Transfer give to partner (102)
        await self.bot.db.mutate(
            self.guild.id,
            (101, 102),
            lambda tx: transfer_give(
                tx,
                self.guild.id,
                101,
                102,
                50,
                sender_exempt=False,
                receiver_exempt=False,
                now=self.now,
            ),
        )

        for uid in (101, 102):
            acc = await self.bot.db.get(UserEconomy, self.guild.id, uid)
            entries = await self.bot.db.list_user_ledger(self.guild.id, uid)
            self.assertGreater(len(entries), 0)
            self.assertEqual(sum(e.delta for e in entries), acc.wallet + acc.bank)

    # 24. Đồng bộ giao diện & Alias -> 100% Components V2, set(vi.json) == set(en.json), 0 xung đột alias (mcf != mcfs)
    async def test_24_v2_ui_locale_parity_and_zero_alias_collisions(self) -> None:
        vi, en = load_locale("vi"), load_locale("en")
        self.assertEqual(set(vi.keys()), set(en.keys()))
        for key in vi:
            f_vi = sorted(
                n for _, n, _, _ in Formatter().parse(vi[key]) if n is not None
            )
            f_en = sorted(
                n for _, n, _, _ in Formatter().parse(en[key]) if n is not None
            )
            self.assertEqual(f_vi, f_en, key)

        seen: dict[str, str] = {}
        for cmd in self.bot.commands:
            for token in (cmd.name, *cmd.aliases):
                lower = token.lower()
                self.assertNotIn(lower, seen, f"Duplicate alias: {lower}")
                seen[lower] = cmd.name

        self.assertEqual(self.bot.get_command("cf").name, "coinflip")  # type: ignore[union-attr]
        self.assertEqual(self.bot.get_command("cfs").name, "confess")  # type: ignore[union-attr]

        econ = self.bot.get_cog("Economy")
        ctx = self._ctx()
        await econ.bal.callback(econ, ctx, None)
        sent_kwargs = ctx.send.await_args.kwargs
        self.assertNotIn("embed", sent_kwargs)
        self.assertNotIn("embeds", sent_kwargs)
        self.assertNotIn("content", sent_kwargs)
        self.assertIsInstance(sent_kwargs["view"], discord.ui.LayoutView)


if __name__ == "__main__":
    unittest.main()
