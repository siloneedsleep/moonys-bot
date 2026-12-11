from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.marriage import MAX_HOUSE_TIER
from bot.config import Settings
from bot.database.models import CoupleData, UserEconomy
from bot.main import Moonys
from bot.services.ledger import (
    CATALOG,
    OWNER_MIN_LOVE_POINTS,
    OWNER_MIN_LOVE_STREAK,
    OWNER_RING_ID,
    OWNER_RING_NAME,
    RING_PRESTIGE_RANK,
    ring_display_name,
)
from bot.ui.economy_v2 import (
    SHOP_CATEGORIES,
    LeaderboardTabButton,
    LeaderboardV2View,
    ShopV2View,
)
from bot.ui.marriage_v2 import (
    DivorceButton,
    DivorceV2View,
    HomeActionButton,
    HomeV2View,
    ProposalActionButton,
    ProposalV2View,
)
from bot.ui.v2_factory import ComponentV2Factory, V2Palette, extract_v2_text
from bot.utils.discord_io import Problem
from bot.utils.embed_factory import Tone
from bot.utils.security_helpers import DEFAULT_BOT_OWNER_ID


def _user_data(uid: int, *, bot: bool = False) -> dict[str, str | bool | None]:
    return {
        "id": str(uid),
        "username": f"user{uid}",
        "discriminator": "0",
        "avatar": "deadbeef" if not bot else None,
        "bot": bot,
    }


class OwnerMarriageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.custom_owner_id = 777001
        self.bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test",
                Path(":memory:"),
                None,
                owner_id=self.custom_owner_id,
            )
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot._connection.user = discord.ClientUser(
            state=self.bot._connection, data=_user_data(500, bot=True)
        )
        assignments = {
            500: [109],
            DEFAULT_BOT_OWNER_ID: [102],
            self.custom_owner_id: [102],
            41: [102],
            42: [102],
            43: [102],
            99: [101],
        }
        self.guild = discord.Guild(
            state=self.bot._connection,
            data={
                "id": "100",
                "name": "Moonys Royal Test",
                "owner_id": "99",
                "icon": "guildicon123",
                "member_count": len(assignments),
                "members": [
                    {
                        "user": _user_data(uid, bot=(uid == 500)),
                        "roles": roles,
                        "flags": 0,
                    }
                    for uid, roles in assignments.items()
                ],
                "roles": [
                    {
                        "id": "100",
                        "name": "@everyone",
                        "permissions": str(
                            discord.Permissions(
                                view_channel=True, send_messages=True
                            ).value
                        ),
                    },
                    {"id": "101", "position": 6, "name": "Staff", "permissions": "0"},
                    {"id": "102", "position": 1, "name": "Member", "permissions": "0"},
                    {"id": "109", "position": 8, "name": "Moonys", "permissions": "0"},
                ],
                "channels": [
                    {
                        "id": "201",
                        "type": 0,
                        "name": "general",
                        "position": 0,
                        "permission_overwrites": [],
                    },
                ],
            },
        )
        allow_guild = patch(
            "bot.cogs.antiscam.is_allowed_guild", return_value=True
        )
        allow_guild.start()
        self.addCleanup(allow_guild.stop)

    def _make_ctx(self, author: discord.Member) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.guild.get_channel(201)
        ctx.author = author
        ctx.interaction = None
        msg = MagicMock(spec=discord.Message)
        msg.id = 91001
        msg.edit = AsyncMock()
        ctx.send = AsyncMock(return_value=msg)
        return ctx

    def _make_inter(
        self, user: discord.Member, message: discord.Message | None = None
    ) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild = self.guild
        inter.guild_id = self.guild.id
        inter.channel = self.guild.get_channel(201)
        inter.user = user
        inter.id = 88101
        inter.message = message or SimpleNamespace(id=77101)
        inter.response.is_done.return_value = False

        async def _mark_done(*args: object, **kwargs: object) -> None:
            inter.response.is_done.return_value = True

        inter.response.defer = AsyncMock(side_effect=_mark_done)
        inter.response.edit_message = AsyncMock(side_effect=_mark_done)
        inter.response.send_message = AsyncMock(side_effect=_mark_done)
        inter.edit_original_response = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    async def test_owner_bot_detection_helper(self) -> None:
        mar = self.bot.get_cog("Marriage")
        assert mar is not None

        self.assertTrue(await mar._is_owner_bot_user(DEFAULT_BOT_OWNER_ID))
        self.assertTrue(await mar._is_owner_bot_user(self.custom_owner_id))
        self.assertFalse(await mar._is_owner_bot_user(41))
        self.assertFalse(await mar._is_owner_bot_user(99))

        with patch.object(
            self.bot,
            "is_owner",
            AsyncMock(side_effect=lambda obj: getattr(obj, "id", 0) == 43),
        ):
            self.assertTrue(await mar._is_owner_bot_user(43))
            self.assertFalse(await mar._is_owner_bot_user(42))

    async def test_owner_bypasses_ring_and_gets_maxed_attributes_and_gold_ui(self) -> None:
        mar = self.bot.get_cog("Marriage")
        assert mar is not None
        owner = self.guild.get_member(DEFAULT_BOT_OWNER_ID)
        partner = self.guild.get_member(41)
        assert owner is not None and partner is not None

        # Owner holds a shop ring to verify it is NOT consumed or deducted.
        await self.bot.db.save(
            UserEconomy(self.guild.id, owner.id, wallet=500, inventory={"ring": 1})
        )
        await self.bot.db.save(UserEconomy(self.guild.id, partner.id, wallet=0))

        marry_ctx = self._make_ctx(owner)
        await mar.marry.callback(mar, marry_ctx, partner)
        prop_view: ProposalV2View = marry_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(prop_view, ProposalV2View)
        self.assertTrue(prop_view.is_owner_couple)
        self.assertEqual(prop_view.children[0].accent_color, 0xF1C40F)
        self.assertEqual(prop_view.children[0].accent_color, ComponentV2Factory.GOLD)
        prop_text = extract_v2_text(prop_view)
        self.assertIn(OWNER_RING_NAME, prop_text)
        self.assertIn("✨ Đặc Quyền Độc Quyền Owner BOT", prop_text)

        accept_btn = next(
            c
            for c in prop_view.walk_children()
            if isinstance(c, ProposalActionButton) and c.decision == "accept"
        )
        acc_inter = self._make_inter(partner, SimpleNamespace(id=777901))
        await accept_btn.callback(acc_inter)
        acc_inter.edit_original_response.assert_awaited_once()
        self.assertEqual(prop_view.children[0].accent_color, 0xF1C40F)
        cert_text = extract_v2_text(prop_view)
        self.assertIn(OWNER_RING_NAME, cert_text)
        self.assertIn("✨ Đặc Quyền Độc Quyền Owner BOT", cert_text)
        self.assertIn("999,999", cert_text)
        self.assertIn("365", cert_text)
        self.assertIn(f"Bậc {MAX_HOUSE_TIER}/{MAX_HOUSE_TIER}", cert_text)

        couple = await self.bot.db.find(CoupleData, self.guild.id, 777901)
        assert couple is not None
        self.assertEqual(couple.ring, OWNER_RING_ID)
        self.assertEqual(couple.tier, MAX_HOUSE_TIER)
        self.assertEqual(couple.house_tier, MAX_HOUSE_TIER)
        self.assertEqual(couple.love_points, OWNER_MIN_LOVE_POINTS)
        self.assertEqual(couple.streak, OWNER_MIN_LOVE_STREAK)
        self.assertEqual(couple.love_streak, OWNER_MIN_LOVE_STREAK)

        owner_wallet = await self.bot.db.get(UserEconomy, self.guild.id, owner.id)
        self.assertEqual(owner_wallet.inventory.get("ring"), 1)
        self.assertEqual(owner_wallet.wallet, 500)

        # Reverse direction: regular user with 0 rings proposing to configured Owner BOT also bypasses!
        regular = self.guild.get_member(42)
        custom_owner = self.guild.get_member(self.custom_owner_id)
        assert regular is not None and custom_owner is not None
        await self.bot.db.save(UserEconomy(self.guild.id, regular.id, wallet=0))
        await self.bot.db.save(UserEconomy(self.guild.id, custom_owner.id, wallet=0))

        rev_ctx = self._make_ctx(regular)
        await mar.marry.callback(mar, rev_ctx, custom_owner)
        rev_view: ProposalV2View = rev_ctx.send.await_args.kwargs["view"]
        self.assertTrue(rev_view.is_owner_couple)
        self.assertEqual(rev_view.children[0].accent_color, 0xF1C40F)

    async def test_regular_users_still_require_ring_from_shop(self) -> None:
        mar = self.bot.get_cog("Marriage")
        assert mar is not None
        m41 = self.guild.get_member(41)
        m42 = self.guild.get_member(42)
        assert m41 is not None and m42 is not None

        await self.bot.db.save(UserEconomy(self.guild.id, 41, wallet=5000))
        await self.bot.db.save(UserEconomy(self.guild.id, 42, wallet=1000))

        with self.assertRaises(Problem) as exc:
            await mar.marry.callback(mar, self._make_ctx(m41), m42)
        self.assertEqual(exc.exception.key, "marriage.err.single_and_ring")

        await self.bot.ledger.buy(self.guild.id, 41, "ring")
        ctx = self._make_ctx(m41)
        await mar.marry.callback(mar, ctx, m42)
        view: ProposalV2View = ctx.send.await_args.kwargs["view"]
        self.assertFalse(view.is_owner_couple)
        self.assertEqual(view.children[0].accent_color, V2Palette.LOVE)

    async def test_owner_runtime_sync_home_love_bank_earn_leaderboard_and_zero_fee_divorce(
        self,
    ) -> None:
        mar = self.bot.get_cog("Marriage")
        econ = self.bot.get_cog("Economy")
        assert mar is not None and econ is not None

        owner = self.guild.get_member(DEFAULT_BOT_OWNER_ID)
        partner = self.guild.get_member(41)
        assert owner is not None and partner is not None

        # Seed a legacy/unmaxed couple record for Owner BOT to verify runtime auto-maxing.
        await self.bot.db.save(
            UserEconomy(self.guild.id, owner.id, wallet=5000, couple=888111)
        )
        await self.bot.db.save(
            UserEconomy(self.guild.id, partner.id, wallet=2000, couple=888111)
        )
        await self.bot.db.save(
            CoupleData(
                self.guild.id,
                888111,
                partners=[owner.id, partner.id],
                married_at=1_750_000_000,
                love_points=10,
                streak=1,
                tier=1,
                bank=0,
                ring="ring",
            )
        )

        # /home (and alias /marriage) auto-maxes stats and uses Royal Gold 0xF1C40F.
        home_ctx = self._make_ctx(owner)
        await mar.home.callback(mar, home_ctx, "view")
        home_view: HomeV2View = home_ctx.send.await_args.kwargs["view"]
        self.assertEqual(home_view.children[0].accent_color, 0xF1C40F)
        home_text = extract_v2_text(home_view)
        self.assertIn(OWNER_RING_NAME, home_text)
        self.assertIn("✨ Đặc Quyền Độc Quyền Owner BOT", home_text)
        self.assertIn("999,999", home_text)
        self.assertIn("365", home_text)
        self.assertIn("Bậc 5/5", home_text)
        self.assertIn("+25%", home_text)
        upgrade_btn = next(
            c
            for c in home_view.walk_children()
            if isinstance(c, HomeActionButton) and c.action == "upgrade"
        )
        self.assertTrue(upgrade_btn.disabled)

        synced = await self.bot.db.find(CoupleData, self.guild.id, 888111)
        assert synced is not None
        self.assertEqual(synced.ring, OWNER_RING_ID)
        self.assertEqual(synced.tier, MAX_HOUSE_TIER)
        self.assertEqual(synced.love_points, OWNER_MIN_LOVE_POINTS)
        self.assertEqual(synced.streak, OWNER_MIN_LOVE_STREAK)

        # /love sends lightweight sweet plain text, keeps streak >= 365, and increments love_points >= 1,000,000.
        love_ctx = self._make_ctx(partner)
        await mar.love.callback(mar, love_ctx)
        sent_text = (
            love_ctx.send.await_args.args[0]
            if love_ctx.send.await_args.args
            else love_ctx.send.await_args.kwargs["content"]
        )
        self.assertIn(f"Người thân yêu {partner.mention} đã gửi 1 điểm yêu thương cho", sent_text)
        self.assertNotIn("view", love_ctx.send.await_args.kwargs)
        self.assertNotIn("embed", love_ctx.send.await_args.kwargs)
        after_love = await self.bot.db.find(CoupleData, self.guild.id, 888111)
        assert after_love is not None
        self.assertEqual(after_love.love_points, OWNER_MIN_LOVE_POINTS + 1)
        self.assertGreaterEqual(after_love.streak, OWNER_MIN_LOVE_STREAK)

        # Both partners receive maxed +25% house bonus on /daily.
        await self.bot.ledger.earn(self.guild.id, partner.id, "daily")
        partner_wallet = await self.bot.db.get(UserEconomy, self.guild.id, partner.id)
        # Base daily day-1 is 500 MC; +25% house bonus = 125 MC => +625 MC total.
        self.assertEqual(partner_wallet.wallet, 2000 + 625)

        # /couple-bank deposit & withdraw both render Royal Gold 0xF1C40F + Owner Ring.
        dep_ctx = self._make_ctx(owner)
        await mar.bank.callback(mar, dep_ctx, "deposit", "1001")
        dep_view = dep_ctx.send.await_args.kwargs["view"]
        self.assertEqual(dep_view.children[0].accent_color, 0xF1C40F)
        self.assertIn(OWNER_RING_NAME, extract_v2_text(dep_view))

        with_ctx = self._make_ctx(partner)
        await mar.bank.callback(mar, with_ctx, "withdraw", "1")
        with_view = with_ctx.send.await_args.kwargs["view"]
        self.assertEqual(with_view.children[0].accent_color, 0xF1C40F)
        self.assertIn(OWNER_RING_NAME, extract_v2_text(with_view))

        # /leaderboard (Top Couples) renders Owner ring cleanly and never crashes on unknown rings.
        await self.bot.db.save(
            CoupleData(
                self.guild.id,
                888222,
                partners=[42, 43],
                love_points=500,
                ring="mystery_custom_ring",
            )
        )
        lb_ctx = self._make_ctx(owner)
        await econ.leaderboard.callback(econ, lb_ctx)
        lb_view: LeaderboardV2View = lb_ctx.send.await_args.kwargs["view"]
        couples_btn = next(
            c
            for c in lb_view.walk_children()
            if isinstance(c, LeaderboardTabButton) and c.kind == "couples"
        )
        await couples_btn.callback(self._make_inter(owner, lb_view.message))
        lb_text = extract_v2_text(lb_view)
        self.assertIn(OWNER_RING_NAME, lb_text)
        self.assertIn("mystery_custom_ring", lb_text)

        # /divorce waives the 20% court fee completely (0% fee, full 1000 MC split).
        owner_before = (await self.bot.db.get(UserEconomy, self.guild.id, owner.id)).wallet
        partner_before = (
            await self.bot.db.get(UserEconomy, self.guild.id, partner.id)
        ).wallet
        div_ctx = self._make_ctx(owner)
        await mar.divorce.callback(mar, div_ctx)
        div_view: DivorceV2View = div_ctx.send.await_args.kwargs["view"]
        self.assertEqual(div_view.children[0].accent_color, 0xF1C40F)
        self.assertIn("0%", extract_v2_text(div_view))

        confirm_btn = next(
            c
            for c in div_view.walk_children()
            if isinstance(c, DivorceButton) and c.decision == "confirm"
        )
        await confirm_btn.callback(self._make_inter(owner, div_view.message))
        owner_after = (await self.bot.db.get(UserEconomy, self.guild.id, owner.id)).wallet
        partner_after = (
            await self.bot.db.get(UserEconomy, self.guild.id, partner.id)
        ).wallet
        self.assertEqual((owner_after - owner_before) + (partner_after - partner_before), 1000)
        self.assertIsNone(await self.bot.db.find(CoupleData, self.guild.id, 888111))

    async def test_owner_ring_hidden_from_shop_and_locale_parity(self) -> None:
        self.assertNotIn(OWNER_RING_ID, CATALOG)
        for keys in SHOP_CATEGORIES.values():
            self.assertNotIn(OWNER_RING_ID, keys)

        econ = self.bot.get_cog("Economy")
        assert econ is not None
        m41 = self.guild.get_member(41)
        assert m41 is not None
        shop_ctx = self._make_ctx(m41)
        await econ.shop.callback(econ, shop_ctx)
        shop_view: ShopV2View = shop_ctx.send.await_args.kwargs["view"]
        shop_text = extract_v2_text(shop_view)
        self.assertNotIn("Owner BOT", shop_text)
        self.assertNotIn(OWNER_RING_ID, shop_text)

        with self.assertRaises(Problem):
            await self.bot.ledger.buy(self.guild.id, 41, OWNER_RING_ID)

        self.assertGreater(
            RING_PRESTIGE_RANK[OWNER_RING_ID], RING_PRESTIGE_RANK["diamond_ring"]
        )
        self.assertEqual(ring_display_name(OWNER_RING_ID, "vi"), OWNER_RING_NAME)
        self.assertEqual(ring_display_name(OWNER_RING_NAME, "en"), OWNER_RING_NAME)
        self.assertEqual(ComponentV2Factory.GOLD, 0xF1C40F)
        self.assertEqual(Tone.GOLD.value, 0xF1C40F)

        locales_dir = Path(__file__).resolve().parents[1] / "bot" / "locales"
        vi = json.loads((locales_dir / "vi.json").read_text(encoding="utf-8"))
        en = json.loads((locales_dir / "en.json").read_text(encoding="utf-8"))
        self.assertEqual(set(vi.keys()), set(en.keys()))
