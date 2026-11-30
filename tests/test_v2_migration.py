from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.config import Settings
from bot.database.models import AutoResponderRule, CoupleData, GuildConfig, UserEconomy
from bot.main import Moonys
from bot.ui.autoresponder_v2 import AutoResponderPanelView
from bot.ui.birthday_v2 import BirthdayConfigView
from bot.ui.economy_v2 import (
    BalanceActionButton,
    BalanceV2View,
    CoinflipSideButton,
    CoinflipV2View,
    ColorHexModal,
    LeaderboardTabButton,
    LeaderboardV2View,
    ShopBuySelect,
    ShopCategoryButton,
    ShopV2View,
)
from bot.ui.embed_builder_v2 import EmbedBuilderView
from bot.ui.giveaway_v2 import GiveawayConfigView
from bot.ui.greeter_v2 import GreeterPanelView
from bot.ui.marriage_v2 import (
    DivorceButton,
    DivorceV2View,
    HomeActionButton,
    HomeV2View,
    ProposalActionButton,
    ProposalV2View,
)
from bot.ui.presence_v2 import PresenceControlView
from bot.ui.security_panel_v2 import SecurityPanelView
from bot.ui.setup_v2 import PAGES, SetupView
from bot.ui.v2_factory import MAX_V2_COMPONENTS, V2Palette, extract_v2_text
from bot.ui.views import (
    GiveawayJoinButton,
    GiveawayListButton,
    IncidentButton,
    RulesAgreeButton,
)
from bot.utils.discord_io import Problem


def _user_data(uid: int, *, bot: bool = False) -> dict[str, str | bool | None]:
    return {
        "id": str(uid),
        "username": f"user{uid}",
        "discriminator": "0",
        "avatar": "deadbeef" if not bot else None,
        "bot": bot,
    }


class V2MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(Settings("offline", "m!", "", "test", Path(":memory:"), None))
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot._connection.user = discord.ClientUser(
            state=self.bot._connection, data=_user_data(500, bot=True)
        )
        assignments = {500: [109], 41: [102], 42: [102], 43: [102], 99: [101]}
        self.guild = discord.Guild(
            state=self.bot._connection,
            data={
                "id": "100",
                "name": "Moonys Test",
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
                    {
                        "id": "103",
                        "position": 2,
                        "name": "Quarantine",
                        "permissions": "0",
                    },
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
                    {
                        "id": "202",
                        "type": 0,
                        "name": "alerts",
                        "position": 1,
                        "permission_overwrites": [],
                    },
                    {
                        "id": "203",
                        "type": 0,
                        "name": "logs",
                        "position": 2,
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
        msg.id = 90001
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
        inter.id = 88001
        inter.message = message or SimpleNamespace(id=77001)
        inter.response.is_done.return_value = False

        async def _mark_done(*args: object, **kwargs: object) -> None:
            inter.response.is_done.return_value = True

        inter.response.defer = AsyncMock(side_effect=_mark_done)
        inter.response.edit_message = AsyncMock(side_effect=_mark_done)
        inter.response.send_message = AsyncMock(side_effect=_mark_done)
        inter.response.send_modal = AsyncMock(side_effect=_mark_done)
        inter.edit_original_response = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    async def test_leaderboard_v2_podium_rank_footer_and_tab_switching(self) -> None:
        econ = self.bot.get_cog("Economy")
        m41 = self.guild.get_member(41)
        m43 = self.guild.get_member(43)
        await self.bot.db.save(UserEconomy(self.guild.id, 41, balance=500))
        await self.bot.db.save(UserEconomy(self.guild.id, 42, balance=1200))
        await self.bot.db.save(UserEconomy(self.guild.id, 43, balance=250))
        await self.bot.db.save(
            CoupleData(
                self.guild.id,
                7001,
                partners=[41, 42],
                married_at=1_700_000_000,
                love_points=99,
            )
        )

        ctx = self._make_ctx(m41)
        await econ.leaderboard.callback(econ, ctx)
        kwargs = ctx.send.await_args.kwargs
        self.assertNotIn("embed", kwargs)
        self.assertNotIn("content", kwargs)
        view: LeaderboardV2View = kwargs["view"]
        self.assertIsInstance(view, LeaderboardV2View)
        self.assertEqual(view.children[0].accent_color, V2Palette.GOLD)
        text = extract_v2_text(view)
        self.assertIn("🥇 <@42>", text)
        self.assertIn("🥈 <@41>", text)
        self.assertIn("🥉 <@43>", text)
        self.assertIn("Hạng của bạn: #2 (500 MoonCoin)", text)

        stranger_inter = self._make_inter(m43, view.message)
        self.assertFalse(await view.interaction_check(stranger_inter))

        couples_btn = next(
            c
            for c in view.walk_children()
            if isinstance(c, LeaderboardTabButton) and c.kind == "couples"
        )
        tab_inter = self._make_inter(m41, view.message)
        await couples_btn.callback(tab_inter)
        tab_inter.response.edit_message.assert_awaited_once()
        edit_kwargs = tab_inter.response.edit_message.await_args.kwargs
        self.assertNotIn("embed", edit_kwargs)
        self.assertEqual(view.children[0].accent_color, V2Palette.LOVE)
        couples_text = extract_v2_text(view)
        self.assertIn("🥇 <@41> 💞 <@42>", couples_text)
        self.assertIn("Hạng của bạn: #1 (99 điểm yêu)", couples_text)

    async def test_bal_shop_buy_earn_rob_and_coinflip_v2_flows(self) -> None:
        econ = self.bot.get_cog("Economy")
        m41 = self.guild.get_member(41)
        m42 = self.guild.get_member(42)
        await self.bot.db.save(
            UserEconomy(
                self.guild.id,
                41,
                balance=3000,
                streak=4,
                jobs=6,
                inventory={"shield": 2},
                couple=8001,
            )
        )
        await self.bot.db.save(
            CoupleData(
                self.guild.id,
                8001,
                partners=[41, 42],
                married_at=1_700_000_000,
                bank=1000,
                tier=1,
            )
        )

        # /bal shows Cash / Couple Bank / Net Worth / Streak bar / Quick actions for self
        bal_ctx = self._make_ctx(m41)
        await econ.bal.callback(econ, bal_ctx, None)
        bal_view: BalanceV2View = bal_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(bal_view, BalanceV2View)
        bal_text = extract_v2_text(bal_view)
        self.assertIn("3,000", bal_text)
        self.assertIn("1,000", bal_text)
        self.assertIn("4,000", bal_text)
        self.assertIn("▰▰▰▰▱▱▱▱▱▱", bal_text)

        # Viewing another member hides quick-action buttons
        other_ctx = self._make_ctx(m42)
        await econ.bal.callback(econ, other_ctx, m41)
        other_view: BalanceV2View = other_ctx.send.await_args.kwargs["view"]
        self.assertFalse(
            any(
                isinstance(c, BalanceActionButton)
                for c in other_view.walk_children()
            )
        )

        # Clicking Daily & Work quick-actions refreshes in-place
        daily_btn = next(
            c
            for c in bal_view.walk_children()
            if isinstance(c, BalanceActionButton) and c.action == "daily"
        )
        daily_inter = self._make_inter(m41, bal_view.message)
        await daily_btn.callback(daily_inter)
        daily_inter.response.edit_message.assert_awaited_once()
        self.assertIn("3,525", extract_v2_text(bal_view))

        work_btn = next(
            c
            for c in bal_view.walk_children()
            if isinstance(c, BalanceActionButton) and c.action == "work"
        )
        await work_btn.callback(self._make_inter(m41, bal_view.message))
        self.assertGreater(
            (await self.bot.db.get(UserEconomy, self.guild.id, 41)).jobs, 6
        )

        shop_btn = next(
            c
            for c in bal_view.walk_children()
            if isinstance(c, BalanceActionButton) and c.action == "shop"
        )
        shop_open_inter = self._make_inter(m41, bal_view.message)
        await shop_btn.callback(shop_open_inter)
        self.assertTrue(
            shop_open_inter.response.send_message.await_args.kwargs["ephemeral"]
        )
        self.assertIsInstance(
            shop_open_inter.response.send_message.await_args.kwargs["view"],
            ShopV2View,
        )

        # /shop category tabs & 1-click purchase Select + ColorHexModal
        shop_ctx = self._make_ctx(m41)
        await econ.shop.callback(econ, shop_ctx)
        shop_view: ShopV2View = shop_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(shop_view, ShopV2View)

        rings_btn = next(
            c
            for c in shop_view.walk_children()
            if isinstance(c, ShopCategoryButton) and c.category == "rings"
        )
        await rings_btn.callback(self._make_inter(m41, shop_view.message))
        select = next(
            c for c in shop_view.walk_children() if isinstance(c, ShopBuySelect)
        )
        self.assertEqual(
            [opt.value for opt in select.options],
            ["ring", "silver_ring", "gold_ring", "diamond_ring"],
        )
        select._values = ["ring"]
        await select.callback(self._make_inter(m41, shop_view.message))
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 41)).inventory["ring"],
            1,
        )

        perks_btn = next(
            c
            for c in shop_view.walk_children()
            if isinstance(c, ShopCategoryButton) and c.category == "perks"
        )
        await perks_btn.callback(self._make_inter(m41, shop_view.message))
        color_select = next(
            c for c in shop_view.walk_children() if isinstance(c, ShopBuySelect)
        )
        color_select._values = ["color"]
        modal_inter = self._make_inter(m41, shop_view.message)
        await color_select.callback(modal_inter)
        color_modal = modal_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(color_modal, ColorHexModal)
        color_modal.color_input._value = "#FF6B8B"
        created_role = MagicMock(spec=discord.Role, id=600)
        created_role.permissions = discord.Permissions.none()
        created_role.managed = False
        created_role.is_assignable.return_value = True
        with (
            patch.object(
                discord.Guild,
                "create_role",
                AsyncMock(return_value=created_role),
            ),
            patch.object(discord.Member, "add_roles", AsyncMock()),
        ):
            sub_inter = self._make_inter(m41, shop_view.message)
            await color_modal.on_submit(sub_inter)
            sub_inter.edit_original_response.assert_awaited_once()
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 41)).color_role, 600
        )

        # Direct /buy, /hunt, /rob, /coinflip V2 flows
        buy_ctx = self._make_ctx(m41)
        await econ.buy.callback(econ, buy_ctx, "charm")
        buy_kwargs = buy_ctx.send.await_args.kwargs
        self.assertNotIn("embed", buy_kwargs)
        self.assertEqual(buy_kwargs["view"].children[0].accent_color, V2Palette.SUCCESS)

        hunt_ctx = self._make_ctx(m41)
        await econ.hunt.callback(econ, hunt_ctx)
        self.assertIn(
            "Bùa may mắn", extract_v2_text(hunt_ctx.send.await_args.kwargs["view"])
        )

        await self.bot.db.save(
            UserEconomy(self.guild.id, 42, balance=500, inventory={"shield": 1})
        )
        rob_ctx = self._make_ctx(m41)
        await econ.rob.callback(econ, rob_ctx, m42)
        self.assertEqual(
            rob_ctx.send.await_args.kwargs["view"].children[0].accent_color,
            V2Palette.WARNING,
        )

        cf_ctx = self._make_ctx(m41)
        await econ.coinflip.callback(econ, cf_ctx, 50, "pick")
        cf_view: CoinflipV2View = cf_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(cf_view, CoinflipV2View)
        heads_btn = next(
            c
            for c in cf_view.walk_children()
            if isinstance(c, CoinflipSideButton) and c.side == "heads"
        )
        cf_inter = self._make_inter(m41, cf_view.message)
        await heads_btn.callback(cf_inter)
        cf_inter.edit_original_response.assert_awaited_once()
        self.assertTrue(cf_view.done)
        self.assertFalse(
            any(isinstance(c, CoinflipSideButton) for c in cf_view.walk_children())
        )
        with self.assertRaises(Problem):
            await cf_view.flip(self._make_inter(m41, cf_view.message), "tails")

    async def test_marriage_proposal_home_bank_and_divorce_v2_flows(self) -> None:
        mar = self.bot.get_cog("Marriage")
        m41 = self.guild.get_member(41)
        m42 = self.guild.get_member(42)
        m43 = self.guild.get_member(43)
        await self.bot.db.save(
            UserEconomy(self.guild.id, 41, balance=3000, inventory={"ring": 1})
        )
        await self.bot.db.save(UserEconomy(self.guild.id, 42, balance=1000))

        # /marry sends LOVE ProposalV2View & morphs in-place into Marriage Certificate
        marry_ctx = self._make_ctx(m41)
        await mar.marry.callback(mar, marry_ctx, m42)
        prop_view: ProposalV2View = marry_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(prop_view, ProposalV2View)
        self.assertFalse(await prop_view.interaction_check(self._make_inter(m41)))
        accept_btn = next(
            c
            for c in prop_view.walk_children()
            if isinstance(c, ProposalActionButton) and c.decision == "accept"
        )
        acc_inter = self._make_inter(m42, SimpleNamespace(id=777123))
        await accept_btn.callback(acc_inter)
        acc_inter.edit_original_response.assert_awaited_once()
        cert_text = extract_v2_text(prop_view)
        self.assertIn("Giấy chứng nhận kết hôn", cert_text)
        self.assertIn("#777123", cert_text)
        self.assertFalse(
            any(
                isinstance(c, ProposalActionButton)
                for c in prop_view.walk_children()
            )
        )

        # /couple-bank deposit updates bank & returns V2 GOLD receipt
        cb_ctx = self._make_ctx(m41)
        await mar.bank.callback(mar, cb_ctx, "deposit", 1000)
        self.assertEqual(
            cb_ctx.send.await_args.kwargs["view"].children[0].accent_color,
            V2Palette.GOLD,
        )

        # /home (including "marriage" alias) opens HomeV2View; both partners allowed, outsider denied
        home_cmd = self.bot.get_command("home")
        self.assertIn("marriage", home_cmd.aliases)
        home_ctx = self._make_ctx(m42)
        await mar.home.callback(mar, home_ctx, "view")
        home_view: HomeV2View = home_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(home_view, HomeV2View)
        self.assertTrue(await home_view.interaction_check(self._make_inter(m41)))
        self.assertTrue(await home_view.interaction_check(self._make_inter(m42)))
        self.assertFalse(await home_view.interaction_check(self._make_inter(m43)))

        love_btn = next(
            c
            for c in home_view.walk_children()
            if isinstance(c, HomeActionButton) and c.action == "love"
        )
        love_inter = self._make_inter(m42, home_view.message)
        await love_btn.callback(love_inter)
        love_inter.response.edit_message.assert_awaited_once()
        self.assertEqual((await self.bot.db.get(CoupleData, self.guild.id, 777123)).love_points, 10)

        up_btn = next(
            c
            for c in home_view.walk_children()
            if isinstance(c, HomeActionButton) and c.action == "upgrade"
        )
        up_inter = self._make_inter(m41, home_view.message)
        await up_btn.callback(up_inter)
        self.assertEqual((await self.bot.db.get(CoupleData, self.guild.id, 777123)).tier, 1)

        # /divorce shows fee/split preview & confirms in-place cleanly
        div_ctx = self._make_ctx(m41)
        await mar.divorce.callback(mar, div_ctx)
        div_view: DivorceV2View = div_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(div_view, DivorceV2View)
        self.assertEqual(div_view.children[0].accent_color, V2Palette.WARNING)
        confirm_btn = next(
            c
            for c in div_view.walk_children()
            if isinstance(c, DivorceButton) and c.decision == "confirm"
        )
        conf_inter = self._make_inter(m41, div_view.message)
        await confirm_btn.callback(conf_inter)
        self.assertEqual(div_view.children[0].accent_color, V2Palette.SLATE)
        self.assertIsNone(await self.bot.db.find(CoupleData, self.guild.id, 777123))

    async def test_security_alerts_persistence_and_harmonized_panel_limits(self) -> None:
        # 1. DynamicItem classes are registered cleanly in Moonys.setup_hook
        registered = set(self.bot._connection._view_store._dynamic_items.values())
        for expected_cls in (
            IncidentButton,
            GiveawayJoinButton,
            GiveawayListButton,
            RulesAgreeButton,
        ):
            self.assertIn(expected_cls, registered)

        cfg = GuildConfig(
            self.guild.id,
            logs=203,
            alerts=202,
            room=201,
            quarantine_role=103,
            staff_roles=[101],
        )
        await self.bot.db.save(cfg)

        # 2. Security.send_alert sends V2 DANGER card with persistent IncidentButtons
        sec_cog = self.bot.get_cog("Security")
        with (
            patch.object(discord.TextChannel, "send", AsyncMock()) as ch_send,
            patch.object(discord.Member, "send", AsyncMock()) as owner_dm,
        ):
            await sec_cog.send_alert(
                self.guild, cfg, "Panic", "Lockdown active", owner=True, incident=555
            )
            self.assertGreaterEqual(ch_send.await_count, 1)
            alert_kwargs = ch_send.await_args_list[0].kwargs
            self.assertNotIn("embed", alert_kwargs)
            self.assertTrue(alert_kwargs["view"].is_persistent())
            self.assertEqual(
                alert_kwargs["view"].children[0].accent_color, V2Palette.DANGER
            )
            owner_dm.assert_awaited_once()
            self.assertTrue(owner_dm.await_args.kwargs["view"].is_persistent())

        # 3. Quarantine.open_case sends persistent V2 dossier in private thread
        quar_cog = self.bot.get_cog("Quarantine")
        target = self.guild.get_member(41)
        fake_thread = MagicMock(spec=discord.Thread, id=666, mention="<#666>", archived=False)
        fake_thread.add_user = AsyncMock()
        fake_thread.send = AsyncMock(return_value=SimpleNamespace(id=667))
        with (
            patch.object(discord.TextChannel, "edit", AsyncMock()),
            patch.object(discord.TextChannel, "send", AsyncMock()),
            patch.object(
                discord.TextChannel,
                "create_thread",
                AsyncMock(return_value=fake_thread),
            ),
            patch.object(discord.Member, "edit", AsyncMock()),
        ):
            await quar_cog.open_case(target, "Suspect")
        dossier_kwargs = fake_thread.send.await_args.kwargs
        self.assertNotIn("embed", dossier_kwargs)
        self.assertTrue(dossier_kwargs["view"].is_persistent())
        self.assertEqual(
            [
                b.action
                for b in dossier_kwargs["view"].walk_children()
                if isinstance(b, IncidentButton)
            ],
            ["restore", "ban"],
        )

        # 4. Antiscam._timeout_with_appeal & ensure_trap emit pure V2 cards
        anti_cog = self.bot.get_cog("Antiscam")
        with (
            patch.object(discord.Member, "timeout", AsyncMock()),
            patch.object(discord.Member, "send", AsyncMock()) as appeal_dm,
            patch.object(discord.TextChannel, "edit", AsyncMock()),
            patch.object(
                discord.TextChannel,
                "send",
                AsyncMock(return_value=SimpleNamespace(id=777)),
            ) as trap_send,
        ):
            await anti_cog._timeout_with_appeal(
                self.guild, target, cfg, 9001, "T1", "T2", "ev", "intro", "reason"
            )
            dm_kwargs = appeal_dm.await_args.kwargs
            self.assertNotIn("embed", dm_kwargs)
            self.assertTrue(dm_kwargs["view"].is_persistent())
            await anti_cog.ensure_trap(self.guild, selected=201)
            self.assertTrue(
                any(
                    "embed" not in call.kwargs and "view" in call.kwargs
                    for call in trap_send.await_args_list
                )
            )

        # 5. All harmonized V2 panels stay strictly <= 40 total_children_count
        owner_cog = self.bot.get_cog("Owner")
        target_ch = self.guild.get_channel(201)
        panels: list[discord.ui.LayoutView] = [
            *(SetupView(self.bot, 99, cfg, p) for p in range(len(PAGES))),
            SecurityPanelView(self.bot, self.guild.id, 99, cfg),
            *(
                GreeterPanelView(self.bot, self.guild, 99, cfg, tab=tab)  # type: ignore[arg-type]
                for tab in ("welcome_1", "welcome_2", "goodbye", "autorole")
            ),
            EmbedBuilderView(self.bot, self.guild, 99, target_ch),
            PresenceControlView(owner_cog, await self.bot.db.presence(), 99),
            BirthdayConfigView(self.bot, self.guild, 99, cfg),
            AutoResponderPanelView(
                self.bot,
                self.bot.get_cog("AutoResponder"),
                self.guild,
                [
                    AutoResponderRule(
                        rule_id="abc123",
                        guild_id=self.guild.id,
                        trigger="hi",
                        response_text="hello",
                    )
                ],
            ),
            GiveawayConfigView(self.bot.get_cog("Giveaway"), self.guild, 99, cfg),
        ]
        for panel in panels:
            self.assertLessEqual(panel.total_children_count, MAX_V2_COMPONENTS, type(panel).__name__)
