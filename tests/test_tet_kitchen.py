from __future__ import annotations

import datetime as dt
import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.help import can_view_command, discover_commands
from bot.cogs.tet_kitchen import TetKitchen
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.models import (
    TET_INGREDIENT_KEYS,
    UserEconomy,
    UserLevelData,
    UserTetInventory,
)
from bot.main import Moonys
from bot.ui.tet_kitchen_v2 import BepLuaView, TetTradeView
from bot.ui.tet_v2 import TetConfigView
from bot.ui.v2_factory import extract_v2_text
from bot.utils.discord_io import Problem
from bot.utils.event_gate import TetEventLockedError, is_event_unlocked

PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")


class TetKitchenTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "tet_kitchen.db"
        self.bot_owner_id = 914831312295165982
        self.guild_owner_id = 909000111222333444
        self.settings = Settings(
            "offline",
            "m!",
            "",
            "test",
            self.db_path,
            None,
            owner_id=self.bot_owner_id,
        )
        self.bot = Moonys(self.settings)
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(
            side_effect=lambda u: getattr(u, "id", None) == self.bot_owner_id
        )

        self.guild = MagicMock(
            spec=discord.Guild,
            id=ALLOWED_GUILD_ID,
            owner_id=self.guild_owner_id,
            icon=None,
        )
        self.guild.name = "Moonys Bếp Lửa HQ"
        self.channel = MagicMock(spec=discord.TextChannel, id=701, guild=self.guild)
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.channel.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=99001, edit=AsyncMock())
        )
        self.ann_channel = MagicMock(spec=discord.TextChannel, id=702, guild=self.guild)
        self.ann_channel.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=99002)
        )
        self.vip_role = MagicMock(spec=discord.Role, id=555001, name="VIP Tết 2027")
        self.guild.get_channel.side_effect = lambda cid: (
            self.ann_channel
            if cid == 702
            else (self.channel if cid == 701 else None)
        )
        self.guild.get_role.side_effect = lambda rid: (
            self.vip_role if rid == 555001 else None
        )
        self.bot.get_guild = MagicMock(return_value=self.guild)

        self.now = 1_800_000_000.0
        self.kitchen = self.bot.cog(TetKitchen)
        self.kitchen.clock = lambda: self.now
        self.bot.ledger.clock = lambda: self.now

        old_created = dt.datetime.fromtimestamp(
            self.now - 30 * 86400, tz=dt.UTC
        )
        young_created = dt.datetime.fromtimestamp(
            self.now - 3 * 86400, tz=dt.UTC
        )

        self.owner_bot = self._member(self.bot_owner_id, "SiloOwner", old_created)
        self.owner_server = self._member(self.guild_owner_id, "GuildOwner", old_created)
        self.alice = self._member(100000000000000501, "Alice", old_created)
        self.bob = self._member(100000000000000502, "Bob", old_created)
        self.newbie_age = self._member(100000000000000503, "AltAge", young_created)
        self.newbie_lvl = self._member(100000000000000504, "AltLvl", old_created)
        self.bot_user = self._member(
            100000000000000999, "HelperBot", old_created, is_bot=True
        )

        members = {
            m.id: m
            for m in (
                self.owner_bot,
                self.owner_server,
                self.alice,
                self.bob,
                self.newbie_age,
                self.newbie_lvl,
                self.bot_user,
            )
        }
        self.guild.get_member.side_effect = lambda uid: members.get(uid)

        for m in (self.owner_bot, self.owner_server, self.alice, self.bob, self.newbie_age):
            await self.bot.db.save(UserLevelData(self.guild.id, m.id, level=5, xp=1500))
        await self.bot.db.save(
            UserLevelData(self.guild.id, self.newbie_lvl.id, level=1, xp=0)
        )

    def _member(
        self,
        uid: int,
        name: str,
        created_at: dt.datetime,
        *,
        is_bot: bool = False,
    ) -> MagicMock:
        m = MagicMock(spec=discord.Member, id=uid, bot=is_bot, guild=self.guild)
        m.name = name.lower()
        m.display_name = name
        m.mention = f"<@{uid}>"
        m.roles = []
        m.created_at = created_at
        m.display_avatar = MagicMock()
        m.display_avatar.url = "https://cdn.discordapp.com/embed/avatars/0.png"
        m.add_roles = AsyncMock()
        m.guild_permissions = discord.Permissions.none()
        return m

    def _ctx(self, author: MagicMock, *, slash: bool = False) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.channel
        ctx.author = author
        ctx.interaction = MagicMock(spec=discord.Interaction) if slash else None
        ctx.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=99010, edit=AsyncMock())
        )
        return ctx

    def _interaction(self, user: MagicMock) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild = self.guild
        inter.guild_id = self.guild.id
        inter.channel = self.channel
        inter.user = user
        inter.response = MagicMock()
        inter.response.is_done.return_value = False
        inter.response.send_message = AsyncMock()
        inter.response.edit_message = AsyncMock()
        return inter

    async def test_event_gate_locks_members_and_allows_owner_early_access(self) -> None:
        # Lock Tết event via future tet_unlock_at
        await self.bot.db.update_tet_config(
            self.guild.id,
            enabled=True,
            tet_unlock_at=self.now + 7200.0,
        )
        self.assertFalse(
            await is_event_unlocked(self.bot, self.guild.id, "tet", now=self.now)
        )

        # Regular member is locked out of all 4 commands with countdown card
        for coro_fn in (
            lambda c: self.kitchen.nguyenlieu.callback(self.kitchen, c),
            lambda c: self.kitchen.goibanh.callback(self.kitchen, c),
            lambda c: self.kitchen.bepbanh.callback(self.kitchen, c),
            lambda c: self.kitchen.traodoi.callback(
                self.kitchen, c, self.bob, "la_dong", 1, "gao_nep", 1
            ),
        ):
            ctx = self._ctx(self.alice, slash=True)
            with self.assertRaises(TetEventLockedError):
                await coro_fn(ctx)
            lock_text = extract_v2_text(ctx.send.await_args.kwargs["view"])
            self.assertIn("Sự Kiện Tết Chưa Mở Khóa", lock_text)
            self.assertTrue(ctx.send.await_args.kwargs.get("ephemeral"))

        # Passive chat & activity drops do NOT roll while Tết is locked
        msg = MagicMock(spec=discord.Message, guild=self.guild, author=self.alice, channel=self.channel)
        with patch.object(self.kitchen.sys_rng, "random", return_value=0.0):
            self.assertIsNone(
                await self.kitchen.maybe_drop_chat_ingredient(msg, now=self.now)
            )
            self.assertIsNone(
                await self.kitchen.maybe_drop_activity_ingredient(
                    self.guild.id, self.alice.id, now=self.now
                )
            )

        # Owner BOT & Owner Server bypass the EventGate (Early Access!)
        for owner in (self.owner_bot, self.owner_server):
            ctx_nl = self._ctx(owner, slash=True)
            await self.kitchen.nguyenlieu.callback(self.kitchen, ctx_nl)
            self.assertIn(
                "Túi Nguyên Liệu Tết",
                extract_v2_text(ctx_nl.send.await_args.kwargs["view"]),
            )
            ctx_gb = self._ctx(owner, slash=True)
            await self.kitchen.goibanh.callback(self.kitchen, ctx_gb)
            self.assertIsInstance(ctx_gb.send.await_args.kwargs["view"], BepLuaView)

        # Unlock Tết when clock passes tet_unlock_at -> passive drops & member commands work!
        self.now += 7201.0
        self.assertTrue(
            await is_event_unlocked(self.bot, self.guild.id, "tet", now=self.now)
        )
        with (
            patch.object(self.kitchen.sys_rng, "random", return_value=0.05),
            patch.object(self.kitchen.sys_rng, "choice", return_value="la_dong"),
        ):
            dropped_chat = await self.kitchen.maybe_drop_chat_ingredient(
                msg, now=self.now
            )
        self.assertEqual(dropped_chat, "la_dong")
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.await_args.kwargs.get("delete_after"), 8.0)

        # Chat drop cooldown (45s) prevents immediate second drop
        with patch.object(self.kitchen.sys_rng, "random", return_value=0.05):
            self.assertIsNone(
                await self.kitchen.maybe_drop_chat_ingredient(msg, now=self.now + 10.0)
            )

        # Activity drop awards rare ingredient when rolled
        with (
            patch.object(self.kitchen.sys_rng, "random", return_value=0.10),
            patch.object(self.kitchen.sys_rng, "choices", return_value=["thit_mo"]),
        ):
            dropped_act = await self.kitchen.maybe_drop_activity_ingredient(
                self.guild.id, self.alice.id, now=self.now
            )
        self.assertEqual(dropped_act, "thit_mo")
        inv_after = await self.bot.db.get_user_tet_inventory(
            self.guild.id, self.alice.id
        )
        self.assertEqual(inv_after.ingredients["la_dong"], 1)
        self.assertEqual(inv_after.ingredients["thit_mo"], 1)

    async def test_crafting_hop_mut_banh_chung_vip_role_and_mam_co(self) -> None:
        await self.bot.db.update_tet_config(
            self.guild.id,
            enabled=True,
            announcement_channel_id=702,
            tet_vip_role_id=555001,
        )
        await self.bot.db.save(UserEconomy(self.guild.id, self.alice.id, level=50, xp=0))
        # Seed ingredients for 1 hop_mut + 1 banh_chung + 1 mam_co (plus extra for mam_co check)
        await self.bot.db.upsert_user_tet_inventory(
            UserTetInventory(
                guild_id=self.guild.id,
                id=self.alice.id,
                ingredients={
                    "la_dong": 10,
                    "gao_nep": 10,
                    "lat_tre": 10,
                    "dau_xanh": 5,
                    "thit_mo": 5,
                },
            )
        )

        # 1) Craft Hộp Mứt Tết via BepLuaView button handler
        ctx_gb = self._ctx(self.alice, slash=True)
        await self.kitchen.goibanh.callback(self.kitchen, ctx_gb)
        bep_view: BepLuaView = ctx_gb.send.await_args.kwargs["view"]
        inter_mut = self._interaction(self.alice)
        await bep_view.handle_craft(inter_mut, "hop_mut")
        inter_mut.response.edit_message.assert_awaited_once()

        inv_1 = await self.bot.db.get_user_tet_inventory(self.guild.id, self.alice.id)
        self.assertEqual(inv_1.hop_mut, 1)
        self.assertEqual(inv_1.chef_points, 10)
        self.assertEqual(inv_1.ingredients["la_dong"], 8)
        self.assertEqual(inv_1.ingredients["gao_nep"], 9)
        eco_1 = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        self.assertEqual(eco_1.wallet, 50_000)

        # 2) Craft Bánh Chưng Hoàn Chỉnh -> grants +300k MC, +1k XP, +1 ticket, +100 pts, & VIP Role!
        inter_bc = self._interaction(self.alice)
        await bep_view.handle_craft(inter_bc, "banh_chung")
        self.alice.add_roles.assert_awaited_once()
        self.ann_channel.send.assert_awaited_once()

        inv_2 = await self.bot.db.get_user_tet_inventory(self.guild.id, self.alice.id)
        self.assertEqual(inv_2.banh_chung, 1)
        self.assertEqual(inv_2.raffle_tickets, 1)
        self.assertEqual(inv_2.chef_points, 110)
        self.assertTrue(inv_2.vip_role_claimed)
        eco_2 = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        self.assertEqual(eco_2.wallet, 350_000)

        # 3) Craft 2 more Bánh Chưng + 1 more Hộp Mứt so Alice has 3 Bánh Chưng + 2 Hộp Mứt + 1 Thịt Mỡ
        await self.kitchen.craft_recipe_for_user(self.guild, self.alice, "hop_mut")
        await self.kitchen.craft_recipe_for_user(self.guild, self.alice, "banh_chung")
        await self.kitchen.craft_recipe_for_user(self.guild, self.alice, "banh_chung")
        # VIP role only announced/granted once
        self.assertEqual(self.alice.add_roles.await_count, 1)

        out_mam = await self.kitchen.craft_recipe_for_user(
            self.guild, self.alice, "mam_co"
        )
        self.assertEqual(out_mam.coins_rewarded, 1_500_000)
        self.assertEqual(out_mam.xp_rewarded, 5_000)
        self.assertEqual(out_mam.tickets_rewarded, 5)
        self.assertEqual(out_mam.points_rewarded, 500)
        inv_3 = out_mam.inventory
        self.assertEqual(inv_3.mam_co, 1)
        self.assertEqual(inv_3.banh_chung, 0)
        self.assertEqual(inv_3.hop_mut, 0)
        self.assertEqual(inv_3.raffle_tickets, 8)
        self.assertEqual(inv_3.chef_points, 820)

        # /bepbanh Top Chef Leaderboard displays Alice at rank 1
        top_ctx = self._ctx(self.bob)
        await self.kitchen.bepbanh.callback(self.kitchen, top_ctx)
        top_text = extract_v2_text(top_ctx.send.await_args.kwargs["view"])
        self.assertIn("Alice", top_text)
        self.assertIn("820", top_text)

        # Owner Test Grant button inside TetConfigView grants +10 of each ingredient
        cfg = await self.bot.db.get_tet_config(self.guild.id)
        cfg_view = TetConfigView(self.bot, self.guild, self.owner_bot.id, cfg, lang="vi")
        grant_btn = next(
            btn
            for child in cfg_view.children[0].children
            if isinstance(child, discord.ui.ActionRow)
            for btn in child.children
            if isinstance(btn, discord.ui.Button)
            and "Tặng Nguyên Liệu" in (btn.label or "")
        )
        owner_inter = self._interaction(self.owner_bot)
        await grant_btn.callback(owner_inter)
        owner_inv = await self.bot.db.get_user_tet_inventory(
            self.guild.id, self.owner_bot.id
        )
        for key in TET_INGREDIENT_KEYS:
            self.assertEqual(owner_inv.ingredients[key], 10)

    async def test_traodoi_atomic_swap_mooncoin_sale_and_anti_alt_guards(self) -> None:
        await self.bot.db.update_tet_config(self.guild.id, enabled=True)
        await self.bot.db.upsert_user_tet_inventory(
            UserTetInventory(
                guild_id=self.guild.id,
                id=self.alice.id,
                ingredients={"thit_mo": 3, "la_dong": 2},
            )
        )
        await self.bot.db.upsert_user_tet_inventory(
            UserTetInventory(
                guild_id=self.guild.id,
                id=self.bob.id,
                ingredients={"dau_xanh": 4},
            )
        )
        await self.bot.db.save(UserEconomy(self.guild.id, self.bob.id, wallet=20_000))

        # Anti-alt checks: self, bot, account < 14 days, level < 3
        with self.assertRaises(Problem) as self_err:
            await self.kitchen.traodoi.callback(
                self.kitchen, self._ctx(self.alice), self.alice, "thit_mo", 1, "dau_xanh", 1
            )
        self.assertEqual(self_err.exception.key, "tet.trade.err_self")

        with self.assertRaises(Problem) as bot_err:
            await self.kitchen.traodoi.callback(
                self.kitchen, self._ctx(self.alice), self.bot_user, "thit_mo", 1, "dau_xanh", 1
            )
        self.assertEqual(bot_err.exception.key, "tet.trade.err_bot")

        with self.assertRaises(Problem) as age_err:
            await self.kitchen.traodoi.callback(
                self.kitchen, self._ctx(self.alice), self.newbie_age, "thit_mo", 1, "dau_xanh", 1
            )
        self.assertEqual(age_err.exception.key, "tet.trade.err_alt_age")

        with self.assertRaises(Problem) as lvl_err:
            await self.kitchen.traodoi.callback(
                self.kitchen, self._ctx(self.alice), self.newbie_lvl, "thit_mo", 1, "dau_xanh", 1
            )
        self.assertEqual(lvl_err.exception.key, "tet.trade.err_alt_level")

        # 1) Ingredient-for-ingredient trade via TetTradeView
        ctx_trade1 = self._ctx(self.alice)
        await self.kitchen.traodoi.callback(
            self.kitchen, ctx_trade1, self.bob, "thit_mo", 1, "dau_xanh", 2
        )
        trade_view1: TetTradeView = ctx_trade1.send.await_args.kwargs["view"]
        inter_bob1 = self._interaction(self.bob)
        await trade_view1.handle_decision(inter_bob1, accept=True)
        self.assertIn(
            "Giao dịch thành công",
            extract_v2_text(inter_bob1.response.edit_message.await_args.kwargs["view"]),
        )

        alice_inv1 = await self.bot.db.get_user_tet_inventory(self.guild.id, self.alice.id)
        bob_inv1 = await self.bot.db.get_user_tet_inventory(self.guild.id, self.bob.id)
        self.assertEqual((alice_inv1.ingredients["thit_mo"], alice_inv1.ingredients["dau_xanh"]), (2, 2))
        self.assertEqual((bob_inv1.ingredients["thit_mo"], bob_inv1.ingredients["dau_xanh"]), (1, 2))

        # 2) Ingredient-for-MoonCoin sale: Alice sells 1 Thịt Mỡ to Bob for 15,000 MoonCoin
        ctx_trade2 = self._ctx(self.alice)
        await self.kitchen.traodoi.callback(
            self.kitchen, ctx_trade2, self.bob, "thit_mo", 1, "mooncoin", 15_000
        )
        trade_view2: TetTradeView = ctx_trade2.send.await_args.kwargs["view"]
        inter_bob2 = self._interaction(self.bob)
        await trade_view2.handle_decision(inter_bob2, accept=True)

        alice_eco = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        bob_eco = await self.bot.db.get(UserEconomy, self.guild.id, self.bob.id)
        self.assertEqual(alice_eco.wallet, 15_000)
        self.assertEqual(bob_eco.wallet, 5_000)

        # Insufficient MoonCoin rejected gracefully
        with self.assertRaises(Problem) as poor_err:
            await self.kitchen.execute_trade(
                guild_id=self.guild.id,
                sender_id=self.alice.id,
                receiver_id=self.bob.id,
                give_item="la_dong",
                give_amount=1,
                receive_item="mooncoin",
                receive_amount=50_000,
            )
        self.assertEqual(poor_err.exception.key, "tet.trade.err_receiver_insufficient")

    async def test_slash_limit_aliases_help_and_locale_parity(self) -> None:
        slash_cmds = self.bot.tree.get_commands()
        self.assertLessEqual(len(slash_cmds), 100)
        for name in ("nguyenlieu", "goibanh", "traodoi", "bepbanh"):
            self.assertIsNotNone(self.bot.tree.get_command(name))

        all_tokens = [
            tok.lower()
            for cmd in self.bot.commands
            for tok in (cmd.name, *cmd.aliases)
        ]
        self.assertEqual(len(all_tokens), len(set(all_tokens)))

        infos = discover_commands(self.bot)
        for name in ("nguyenlieu", "goibanh", "traodoi", "bepbanh"):
            self.assertIn(name, infos)
            self.assertEqual(infos[name].cog_name, "TetKitchen")
            self.assertTrue(await can_view_command(self.bot, infos[name], self.alice))

        root = Path(__file__).resolve().parents[1] / "bot" / "locales"
        vi_map = json.loads((root / "vi.json").read_text(encoding="utf-8"))
        en_map = json.loads((root / "en.json").read_text(encoding="utf-8"))
        self.assertEqual(set(vi_map.keys()), set(en_map.keys()))
        for key, vi_val in vi_map.items():
            self.assertEqual(
                set(PLACEHOLDER_RE.findall(vi_val)),
                set(PLACEHOLDER_RE.findall(en_map[key])),
                f"Placeholder mismatch in {key}",
            )


if __name__ == "__main__":
    unittest.main()
