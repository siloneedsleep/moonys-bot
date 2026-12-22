from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView

from bot.cogs.animals import Animals
from bot.cogs.economy import Economy, format_mooncoin_balance, is_give_unlimited_owner
from bot.cogs.fun_social import FunSocial
from bot.cogs.gambling import Gambling
from bot.cogs.help import Help
from bot.cogs.progression import Progression
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.adapter import open_repository
from bot.database.models import BotSettings, CoupleData, UserEconomy
from bot.economy.engine import transfer_give
from bot.main import Moonys
from bot.ui.v2_factory import V2Palette, extract_v2_text
from bot.utils.debt_guard import (
    DebtLockedError,
    debt_notification_scope,
    is_command_allowed_in_debt,
)
from bot.utils.discord_io import Problem, RankDenied

PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")


class SetbalInfDebtAndOwnerGiveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "econ_inf_debt.db"
        self.bot_owner_id = 914831312295165982
        self.guild_owner_id = 909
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
        self.guild.name = "Moonys Economy HQ"
        self.channel = MagicMock(
            spec=discord.TextChannel,
            id=401,
            guild=self.guild,
        )
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.channel.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=990002)
        )

        self.bot_owner = self._member(self.bot_owner_id, "OwnerBot")
        self.guild_owner = self._member(self.guild_owner_id, "OwnerServer")
        self.alice = self._member(100000000000000101, "Alice")
        self.bob = self._member(100000000000000102, "Bob")
        self.members = {
            m.id: m
            for m in (self.bot_owner, self.guild_owner, self.alice, self.bob)
        }
        self.guild.get_member.side_effect = lambda uid: self.members.get(uid)
        self.bot.get_guild = MagicMock(return_value=self.guild)

        self.econ = self.bot.cog(Economy)
        self.gambling = self.bot.cog(Gambling)
        self.progression = self.bot.cog(Progression)
        self.fun_social = self.bot.cog(FunSocial)
        self.now = 1_780_000_000.0
        self.bot.ledger.clock = lambda: self.now

    def _member(self, uid: int, name: str) -> MagicMock:
        m = MagicMock(spec=discord.Member, id=uid, bot=False, guild=self.guild)
        m.display_name = name
        m.mention = f"<@{uid}>"
        m.roles = []
        m.status = discord.Status.online
        m.premium_since = None
        m.display_avatar = MagicMock(
            url=f"https://cdn.example.com/{uid}.png",
            read=AsyncMock(return_value=b""),
        )
        m.guild_permissions = discord.Permissions.none()
        return m

    def _ctx(self, author: MagicMock) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.channel
        ctx.author = author
        ctx.interaction = None
        sent_msg = MagicMock(spec=discord.Message, id=990001, edit=AsyncMock())
        ctx.send = AsyncMock(return_value=sent_msg)
        return ctx

    def _inter(self, user: MagicMock) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild = self.guild
        inter.channel = self.channel
        inter.user = user
        inter.message = None
        inter.response.is_done.return_value = True
        inter.response.defer = AsyncMock()
        inter.response.edit_message = AsyncMock()
        inter.edit_original_response = AsyncMock()
        return inter

    async def test_format_helper_and_sqlite_column_migration(self) -> None:
        self.assertEqual(
            format_mooncoin_balance(0, True), "∞ MoonCoin (Vô Cực)"
        )
        self.assertEqual(
            format_mooncoin_balance(-5000, False),
            "-5,000 MoonCoin 🔴 (Đang nợ)",
        )
        self.assertEqual(
            format_mooncoin_balance(12500, False), "12,500 MoonCoin"
        )

        # Create a legacy SQLite DB whose user_economy table lacks infinite_balance
        legacy_path = Path(self.tmp.name) / "legacy.db"
        with contextlib.closing(sqlite3.connect(legacy_path)) as raw_conn:
            raw_conn.executescript(
                "CREATE TABLE records (bucket TEXT, guild INTEGER, id INTEGER,"
                "score INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(bucket,guild,id));"
                "CREATE TABLE user_economy (guild INTEGER NOT NULL, id INTEGER NOT NULL,"
                "wallet INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(guild, id));"
            )
            raw_conn.execute(
                "INSERT INTO records VALUES (?,?,?,?,?)",
                ("wallet", self.guild.id, 77, 500, json.dumps({"guild_id": self.guild.id, "id": 77, "wallet": 500, "balance": 500})),
            )
            raw_conn.execute(
                "INSERT INTO user_economy VALUES (?,?,?)",
                (self.guild.id, 77, 500),
            )
            raw_conn.commit()

        legacy_settings = Settings(
            "offline", "m!", "", "test", legacy_path, None, owner_id=self.bot_owner_id
        )
        repo = await open_repository(legacy_settings)
        try:
            loaded = await repo.get(UserEconomy, self.guild.id, 77)
            self.assertEqual(loaded.wallet, 500)
            self.assertFalse(loaded.infinite_balance)

            loaded.infinite_balance = True
            await repo.save(loaded)

            reloaded = await repo.get(UserEconomy, self.guild.id, 77)
            self.assertTrue(reloaded.infinite_balance)
            self.assertEqual(reloaded.wallet, 500)
        finally:
            await repo.close()

        with contextlib.closing(sqlite3.connect(legacy_path)) as verify_conn:
            cols = {
                row[1]
                for row in verify_conn.execute("PRAGMA table_info(user_economy)").fetchall()
            }
            self.assertIn("infinite_balance", cols)
            inf_col_val = verify_conn.execute(
                "SELECT infinite_balance FROM user_economy WHERE id=77"
            ).fetchone()[0]
            self.assertEqual(inf_col_val, 1)

    async def test_setbal_infinite_spending_display_sorting_and_clear(self) -> None:
        # Grant Alice infinite balance via /setbal @alice inf
        ctx_inf = self._ctx(self.guild_owner)
        await self.econ.setbal.callback(self.econ, ctx_inf, self.alice, "inf", "set")
        alice_eco = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        self.assertTrue(alice_eco.infinite_balance)
        self.assertIsInstance(alice_eco.wallet, int)
        self.assertIn(
            "∞ MoonCoin (Vô Cực)",
            extract_v2_text(ctx_inf.send.await_args.kwargs["view"]),
        )

        # /setbal @alice remove inf warns instead of mutating
        ctx_warn = self._ctx(self.bot_owner)
        await self.econ.setbal.callback(self.econ, ctx_warn, self.alice, "remove", "inf")
        warn_view = ctx_warn.send.await_args.kwargs["view"]
        warn_accent = getattr(
            warn_view.children[0].accent_color,
            "value",
            warn_view.children[0].accent_color,
        )
        self.assertEqual(warn_accent, int(V2Palette.WARNING))
        self.assertTrue(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).infinite_balance
        )

        # Seed Bob with 99,000,000 MC -> Alice (inf) still ranks #1 on /leaderboard & /top
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.bob.id, wallet=99_000_000)
        )
        ctx_bal = self._ctx(self.alice)
        await self.econ.bal.callback(self.econ, ctx_bal, None)
        self.assertIn(
            "∞ MoonCoin (Vô Cực)",
            extract_v2_text(ctx_bal.send.await_args.kwargs["view"]),
        )

        ctx_pf = self._ctx(self.alice)
        await self.fun_social.profile.callback(self.fun_social, ctx_pf, self.alice)
        self.assertIn(
            "∞ MoonCoin (Vô Cực)",
            extract_v2_text(ctx_pf.send.await_args.kwargs["view"]),
        )

        ctx_lb = self._ctx(self.alice)
        await self.econ.leaderboard.callback(self.econ, ctx_lb)
        lb_text = extract_v2_text(ctx_lb.send.await_args.kwargs["view"])
        self.assertLess(lb_text.index(f"<@{self.alice.id}>"), lb_text.index(f"<@{self.bob.id}>"))
        self.assertIn("∞ MoonCoin (Vô Cực)", lb_text)

        top_rows = await self.progression.ranks(self.guild.id, "mooncoin")
        self.assertEqual(top_rows[0][0], self.alice.id)

        # Alice buys diamond_ring (50,000 MC), transfers 10,000 MC to Bob, and plays coinflip without depleting infinite status
        ctx_buy = self._ctx(self.alice)
        await self.econ.buy.callback(self.econ, ctx_buy, "diamond_ring")
        alice_after_buy = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        self.assertTrue(alice_after_buy.infinite_balance)
        self.assertEqual(alice_after_buy.inventory.get("diamond_ring"), 1)

        ctx_give = self._ctx(self.alice)
        await self.econ.give.callback(self.econ, ctx_give, self.bob, "10000")
        give_view = ctx_give.send.await_args.kwargs["view"]
        with patch("bot.ui.economy_v2.restriction", AsyncMock(return_value=None)):
            await give_view.decide(self._inter(self.alice), True)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.bob.id)).wallet,
            99_010_000,
        )
        self.assertTrue(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).infinite_balance
        )

        # Gambling bet within MAX_BET works without depleting balance; above MAX_BET still rejected
        game = await self.bot.ledger.games.begin(
            self.guild.id, self.alice.id, "5000", kind="coinflip"
        )
        await self.bot.ledger.games.finish(game, 0)
        self.assertTrue(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).infinite_balance
        )
        with self.assertRaises(Problem):
            await self.bot.ledger.games.begin(
                self.guild.id, self.alice.id, "999999999", kind="coinflip"
            )

        # Couple-bank deposit with infinite balance credits couple bank without depleting infinite status
        couple = CoupleData(
            self.guild.id,
            555,
            partners=[self.alice.id, self.bob.id],
            married_at=int(self.now),
        )
        await self.bot.db.save(couple)
        alice_married = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        alice_married.couple = 555
        await self.bot.db.save(alice_married)
        moved, _ = await self.bot.ledger.bank_move(
            self.guild.id, self.alice.id, "deposit", "25000"
        )
        self.assertEqual(moved, 25_000)
        self.assertEqual(
            (await self.bot.db.find(CoupleData, self.guild.id, 555)).bank, 25_000
        )
        self.assertTrue(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).infinite_balance
        )

        # /setbal @alice set 1000 clears infinite_balance=False and sets wallet=1000
        ctx_clear = self._ctx(self.guild_owner)
        await self.econ.setbal.callback(self.econ, ctx_clear, self.alice, "1000", "set")
        cleared = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        self.assertFalse(cleared.infinite_balance)
        self.assertEqual(cleared.wallet, 1000)

    async def test_setbal_negative_debt_blocks_spending_and_pays_down_on_earn(self) -> None:
        # 1. Put Alice into debt via msetbal @alice remove 5000 (from 1000 -> -4000)
        await self.bot.db.save(UserEconomy(self.guild.id, self.alice.id, wallet=1000))
        ctx_rem = self._ctx(self.guild_owner)
        await self.econ.setbal.callback(self.econ, ctx_rem, self.alice, "remove", "5000")
        alice_debt = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        self.assertEqual(alice_debt.wallet, -4000)
        rem_view = ctx_rem.send.await_args.kwargs["view"]
        rem_accent = getattr(
            rem_view.children[0].accent_color,
            "value",
            rem_view.children[0].accent_color,
        )
        self.assertEqual(rem_accent, int(V2Palette.WARNING))
        self.assertIn("🔴 (Đang nợ)", extract_v2_text(rem_view))

        # 2. Direct negative /setbal @bob -5000 also works (plus prefix tru shorthand)
        ctx_neg = self._ctx(self.bot_owner)
        await self.econ.setbal.callback(self.econ, ctx_neg, self.bob, "-5000", "set")
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.bob.id)).wallet,
            -5000,
        )
        await self.econ.setbal.callback(self.econ, ctx_neg, self.bob, "tru", "500")
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.bob.id)).wallet,
            -5500,
        )

        # Prefix StringView parsing supports "vô cực" (two words) and "tru 5000"
        parse_ctx = self._ctx(self.bot_owner)
        parse_ctx.command = self.bot.get_command("setbal")
        parse_ctx.prefix = "m"
        parse_ctx.current_parameter = None
        parse_ctx.view = StringView(f"<@{self.bob.id}> vô cực")
        parse_ctx.message = MagicMock(attachments=[])
        await parse_ctx.command._parse_arguments(parse_ctx)
        self.assertEqual(parse_ctx.args[-2:], ["vocuc", "set"])

        # 3. Indebted Alice (-4,000 MC) is blocked from /give, /buy, gambling, /lottery, and /couple-bank deposit
        with self.assertRaises(Problem) as give_err:
            await self.econ.give.callback(
                self.econ, self._ctx(self.alice), self.bob, "100"
            )
        self.assertEqual(give_err.exception.key, "economy.err.in_debt")
        self.assertIn("-4,000 MoonCoin 🔴 (Đang nợ)", give_err.exception.render("vi"))

        with self.assertRaises(Problem) as buy_err:
            await self.bot.ledger.buy(self.guild.id, self.alice.id, "shield")
        self.assertEqual(buy_err.exception.key, "economy.err.in_debt")

        with self.assertRaises(Problem) as bet_err:
            await self.bot.ledger.games.begin(
                self.guild.id, self.alice.id, "100", kind="blackjack"
            )
        self.assertEqual(bet_err.exception.key, "economy.err.in_debt")

        with self.assertRaises(Problem) as lot_err:
            await self.gambling.lottery.callback(
                self.gambling, self._ctx(self.alice), "100"
            )
        self.assertEqual(lot_err.exception.key, "economy.err.in_debt")

        # 4. Earning via /work and /daily pays down debt naturally until wallet > 0
        with patch.object(self.bot.ledger.random, "randint", return_value=80):
            await self.bot.ledger.earn(self.guild.id, self.alice.id, "work")
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            -3920,
        )
        await self.bot.ledger.earn(self.guild.id, self.alice.id, "daily")
        after_daily = (
            await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        ).wallet
        self.assertGreater(after_daily, -3920)

        # Owner attempting /give to indebted Alice is BLOCKED (must use /setbal or Alice earns out of debt)
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.guild_owner.id, wallet=10_000)
        )
        ctx_blocked_give = self._ctx(self.guild_owner)
        await self.econ.give.callback(
            self.econ, ctx_blocked_give, self.alice, "5000"
        )
        blocked_view = ctx_blocked_give.send.await_args.kwargs["view"]
        blocked_text = extract_v2_text(blocked_view)
        self.assertIn("Không thể chuyển tiền", blocked_text)
        self.assertIn(f"<@{self.alice.id}>", blocked_text)
        self.assertIn("đang bị dính nợ", blocked_text)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            after_daily,
        )

        # Even inside the ordered two-user locked transfer_give transaction, indebted receiver is rejected
        with self.assertRaises(Problem) as recv_err:
            await self.bot.db.mutate(
                self.guild.id,
                (self.bot_owner.id, self.alice.id),
                lambda tx: transfer_give(
                    tx,
                    self.guild.id,
                    self.bot_owner.id,
                    self.alice.id,
                    5000,
                    sender_exempt=True,
                    receiver_exempt=True,
                    owner_unlimited=True,
                    now=self.now,
                ),
            )
        self.assertEqual(recv_err.exception.key, "economy.err.receiver_in_debt")

        # Owner clears Alice's debt via /setbal -> wallet > 0 -> /buy succeeds!
        ctx_forgive = self._ctx(self.guild_owner)
        await self.econ.setbal.callback(
            self.econ, ctx_forgive, self.alice, "1000", "set"
        )
        cleared_wallet = (
            await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        ).wallet
        self.assertEqual(cleared_wallet, 1000)
        await self.bot.ledger.buy(self.guild.id, self.alice.id, "shield")

    async def test_global_debt_lockdown_blocks_all_gambling_and_general_commands_and_allows_earning(
        self,
    ) -> None:
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.alice.id, wallet=-500)
        )

        # 1) ALL gambling & general commands (Prefix/Hybrid) are blocked by global debt guard
        locked_prefix_commands = (
            "slots",
            "coinflip",
            "blackjack",
            "mines",
            "highlow",
            "snailgarden",
            "lottery",
            "baucua",
            "give",
            "shop",
            "buy",
            "bank",
            "rob",
            "marry",
            "couple-bank",
            "divorce",
            "home",
            "lixi",
            "gieoque",
            "ask",
            "voiceai",
            "noi",
            "confess",
            "hug",
        )
        for cmd_name in locked_prefix_commands:
            cmd = self.bot.get_command(cmd_name)
            self.assertIsNotNone(cmd, f"Command {cmd_name} should exist")
            assert cmd is not None
            ctx = self._ctx(self.alice)
            ctx.command = cmd
            with self.assertRaises(DebtLockedError, msg=f"{cmd_name} should be locked"):
                await cmd.can_run(ctx)
            lock_kwargs = ctx.send.await_args.kwargs
            self.assertEqual(lock_kwargs.get("delete_after"), 12.0)
            lock_view = lock_kwargs["view"]
            lock_text = extract_v2_text(lock_view)
            self.assertIn("Tài Khoản Đang Bị Khóa Do Nợ Tiền", lock_text)
            self.assertIn("-500 MoonCoin 🔴 (Đang nợ)", lock_text)
            self.assertIn("/daily", lock_text)
            accent = getattr(
                lock_view.children[0].accent_color,
                "value",
                lock_view.children[0].accent_color,
            )
            self.assertEqual(accent, int(V2Palette.DANGER))

        # 2) Slash CommandTree interaction_check also blocks locked slash commands with ephemeral DANGER V2 card
        for slash_name in ("slots", "coinflip", "baucua", "shop", "marry", "ask", "winter shop", "fun 8b"):
            self.assertFalse(is_command_allowed_in_debt(slash_name))
            slash_inter = MagicMock(spec=discord.Interaction)
            slash_inter.client = self.bot
            slash_inter.guild_id = ALLOWED_GUILD_ID
            slash_inter.guild = self.guild
            slash_inter.channel = self.channel
            slash_inter.user = self.alice
            slash_inter.type = discord.InteractionType.application_command
            slash_inter.command = MagicMock(qualified_name=slash_name, extras={})
            slash_inter.response.is_done.return_value = False
            slash_inter.response.send_message = AsyncMock()
            with self.assertRaises(DebtLockedError):
                await self.bot.tree.interaction_check(slash_inter)
            send_kw = slash_inter.response.send_message.await_args.kwargs
            self.assertTrue(send_kw["ephemeral"])
            self.assertIn("Tài Khoản Đang Bị Khóa Do Nợ Tiền", extract_v2_text(send_kw["view"]))

        # 3) Non-gambling earning commands & essential info commands remain executable while in debt
        allowed_prefix_commands = (
            "daily",
            "work",
            "hunt",
            "sell",
            "sacrifice",
            "huntbot",
            "quests",
            "quest",
            "checklist",
            "giftbox",
            "snowball",
            "snowman",
            "bal",
            "profile",
            "rank",
            "help",
        )
        for cmd_name in allowed_prefix_commands:
            cmd = self.bot.get_command(cmd_name)
            self.assertIsNotNone(cmd, f"Allowed command {cmd_name} should exist")
            assert cmd is not None
            ctx = self._ctx(self.alice)
            ctx.command = cmd
            self.assertTrue(
                await cmd.can_run(ctx),
                f"{cmd_name} should remain allowed while in debt",
            )

        # Verify /hunt actually executes while Alice has wallet=-500 (waives 5 MC fee so she can hunt & sell)
        animals_cog = self.bot.cog(Animals)
        hunt_ctx = self._ctx(self.alice)
        await animals_cog.hunt_animals(hunt_ctx)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            -500,
        )

        # Verify Owners are exempt from debt lock even if wallet < 0
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.guild_owner.id, wallet=-1000)
        )
        owner_ctx = self._ctx(self.guild_owner)
        owner_ctx.command = self.bot.get_command("shop")
        assert owner_ctx.command is not None
        self.assertTrue(await owner_ctx.command.can_run(owner_ctx))

    async def test_earning_reduces_debt_and_triggers_cleared_celebration_and_unlock(
        self,
    ) -> None:
        # Start Alice at -500 MC
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.alice.id, wallet=-500)
        )
        self.channel.send.reset_mock()

        # Step 1: Earn +200 MC -> -500 + 200 = -300 (still in debt, NO cleared notice yet, commands still locked)
        with debt_notification_scope(self.channel):
            _, cleared_1 = await self.bot.db.mutate(
                self.guild.id,
                (self.alice.id,),
                lambda tx: tx.apply_wallet_delta(
                    self.guild.id, self.alice.id, 200, reason="work"
                ),
            )
        self.assertFalse(cleared_1)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            -300,
        )
        self.channel.send.assert_not_awaited()

        locked_ctx = self._ctx(self.alice)
        locked_ctx.command = self.bot.get_command("slots")
        assert locked_ctx.command is not None
        with self.assertRaises(DebtLockedError):
            await locked_ctx.command.can_run(locked_ctx)

        # Step 2: Earn +400 MC -> -300 + 400 = +100 -> debt cleared! Triggers celebration V2 card & unlocks all commands!
        with debt_notification_scope(self.channel):
            _, cleared_2 = await self.bot.db.mutate(
                self.guild.id,
                (self.alice.id,),
                lambda tx: tx.apply_wallet_delta(
                    self.guild.id, self.alice.id, 400, reason="daily"
                ),
            )
        self.assertTrue(cleared_2)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            100,
        )
        self.channel.send.assert_awaited_once()
        celeb_kw = self.channel.send.await_args.kwargs
        celeb_view = celeb_kw["view"]
        celeb_text = extract_v2_text(celeb_view)
        self.assertIn("Chúc Mừng! Bạn Đã Được Xóa Nợ", celeb_text)
        self.assertIn(f"<@{self.alice.id}>", celeb_text)
        self.assertIn("100 MoonCoin", celeb_text)
        self.assertIn("đã được mở khóa trở lại", celeb_text)
        self.assertTrue(celeb_kw["allowed_mentions"].users)
        celeb_accent = getattr(
            celeb_view.children[0].accent_color,
            "value",
            celeb_view.children[0].accent_color,
        )
        self.assertEqual(celeb_accent, int(V2Palette.SUCCESS))

        # Immediately after debt clearance, previously locked commands (slots, shop, give) are unlocked!
        for unlocked_name in ("slots", "coinflip", "shop", "give", "marry"):
            cmd = self.bot.get_command(unlocked_name)
            assert cmd is not None
            ok_ctx = self._ctx(self.alice)
            ok_ctx.command = cmd
            self.assertTrue(await cmd.can_run(ok_ctx))

        # Also test real /work earning crossing from -50 -> +30 triggers celebration via Economy.work!
        self.channel.send.reset_mock()
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.bob.id, wallet=-50)
        )
        work_ctx = self._ctx(self.bob)
        with patch.object(self.bot.ledger.random, "randint", return_value=80):
            await self.econ.work.callback(self.econ, work_ctx)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.bob.id)).wallet,
            30,
        )
        self.channel.send.assert_awaited_once()
        self.assertIn(
            "Chúc Mừng! Bạn Đã Được Xóa Nợ",
            extract_v2_text(self.channel.send.await_args.kwargs["view"]),
        )

    async def test_owner_give_bypasses_all_quotas_and_per_tx_limits_both_directions(self) -> None:
        self.assertTrue(
            await is_give_unlimited_owner(
                self.bot, self.guild, self.bot_owner.id
            )
        )
        self.assertTrue(
            await is_give_unlimited_owner(
                self.bot, self.guild, self.guild_owner.id
            )
        )
        self.assertFalse(
            await is_give_unlimited_owner(self.bot, self.guild, self.alice.id)
        )

        # Reject /give @user inf even for Owner
        await self.bot.db.save(
            UserEconomy(
                self.guild.id, self.bot_owner.id, wallet=0, infinite_balance=True
            )
        )
        with self.assertRaises(Problem) as inf_err:
            await self.econ.give.callback(
                self.econ, self._ctx(self.bot_owner), self.alice, "inf"
            )
        self.assertEqual(inf_err.exception.key, "economy.err.give_no_inf")

        async def _confirm_give(sender: MagicMock, receiver: MagicMock, raw_amt: str) -> str:
            ctx = self._ctx(sender)
            await self.econ.give.callback(self.econ, ctx, receiver, raw_amt)
            view = ctx.send.await_args.kwargs["view"]
            with patch("bot.ui.economy_v2.restriction", AsyncMock(return_value=None)):
                await view.decide(self._inter(sender), True)
            return extract_v2_text(view)

        # 1. Owner BOT (infinite_balance=True) -> Alice: 2,000,000,000 MC (exceeds MAX_AMOUNT 1B & Alice's 50k daily receive cap!)
        res1 = await _confirm_give(self.bot_owner, self.alice, "2000000000")
        self.assertIn("Đã chuyển", res1)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            2_000_000_000,
        )
        self.assertTrue(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.bot_owner.id)).infinite_balance
        )

        # 2. Regular member Alice -> Owner Server: 1,500,000,000 MC (exceeds Alice's 50k daily send cap & 1B per-tx cap!)
        res2 = await _confirm_give(self.alice, self.guild_owner, "1500000000")
        self.assertIn("Đã chuyển", res2)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.guild_owner.id)).wallet,
            1_500_000_000,
        )

        # 3. Owner Server -> Regular member Bob: 5,000,000 MC (exceeds Bob's 50k daily receive cap!)
        res3 = await _confirm_give(self.guild_owner, self.bob, "5m")
        self.assertIn("Đã chuyển", res3)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.bob.id)).wallet,
            5_000_000,
        )

        # 4. Regular member Bob -> Owner BOT (finite wallet): 2,000,000 MC (exceeds Bob's 50k daily send cap!)
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.bot_owner.id, wallet=0, infinite_balance=False)
        )
        res4 = await _confirm_give(self.bob, self.bot_owner, "2m")
        self.assertIn("Đã chuyển", res4)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.bot_owner.id)).wallet,
            2_000_000,
        )

        # 5. Regular member Alice -> Regular member Bob: 4,100,000 MC is STILL blocked by fixed 4,000,000 daily limit!
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.alice.id, wallet=5_000_000, balance=5_000_000)
        )
        res_regular = await _confirm_give(self.alice, self.bob, "4.1m")
        self.assertIn("Không thể chuyển", res_regular)

        # 6. Locale parity check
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

    async def test_setbal_bot_admin_permissions_guardrails_help_and_audit(self) -> None:
        bot_admin = self._member(100000000000000109, "BotAdmin")
        self.members[bot_admin.id] = bot_admin
        await self.bot.db.save(BotSettings(0, 0, bot_admin_ids=[bot_admin.id]))

        audit_channel = MagicMock(
            spec=discord.TextChannel,
            id=499,
            guild=self.guild,
        )
        audit_channel.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=990099)
        )
        self.guild.get_channel.side_effect = (
            lambda cid: audit_channel if cid == audit_channel.id else None
        )
        await self.bot.db.configure(self.guild.id, logs=audit_channel.id)

        # 1. /help visibility: Bot Admin & Owners see setbal; regular member does not
        help_cog = self.bot.cog(Help)
        admin_vis = await help_cog._visible_commands(bot_admin)
        self.assertIn("setbal", admin_vis)
        self.assertEqual(admin_vis["setbal"].badge, "[Bot Admin]")
        regular_vis = await help_cog._visible_commands(self.alice)
        self.assertNotIn("setbal", regular_vis)

        # 2. Regular member is strictly rejected from /setbal (can_run & callback)
        setbal_cmd = self.bot.get_command("setbal")
        assert setbal_cmd is not None
        reg_ctx = self._ctx(self.alice)
        reg_ctx.command = setbal_cmd
        with self.assertRaises(RankDenied) as reg_err:
            await setbal_cmd.can_run(reg_ctx)
        self.assertEqual(reg_err.exception.rank, "Bot Admin")
        with self.assertRaises(RankDenied):
            await self.econ.setbal.callback(
                self.econ, self._ctx(self.alice), self.bob, "1000", "set"
            )

        # 3. Bot Admin can put regular member into debt via set -50000 and remove, then clear back to >= 0
        admin_ctx = self._ctx(bot_admin)
        admin_ctx.command = setbal_cmd
        self.assertTrue(await setbal_cmd.can_run(admin_ctx))

        await self.econ.setbal.callback(
            self.econ, admin_ctx, self.alice, "-50000", "set"
        )
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            -50_000,
        )
        audit_channel.send.assert_awaited_once()
        audit_debt_text = extract_v2_text(audit_channel.send.await_args.kwargs["view"])
        self.assertIn(f"<@{bot_admin.id}>", audit_debt_text)
        self.assertIn(f"<@{self.alice.id}>", audit_debt_text)
        self.assertIn("Đang khóa nợ", audit_debt_text)

        audit_channel.send.reset_mock()
        await self.econ.setbal.callback(
            self.econ, self._ctx(bot_admin), self.alice, "remove", "5000"
        )
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            -55_000,
        )
        audit_channel.send.assert_awaited_once()

        # Clearing debt back to 0 triggers debt-cleared celebration & logs cleared status
        self.channel.send.reset_mock()
        audit_channel.send.reset_mock()
        await self.econ.setbal.callback(
            self.econ, self._ctx(bot_admin), self.alice, "0", "set"
        )
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            0,
        )
        self.channel.send.assert_awaited_once()
        self.assertIn(
            "Chúc Mừng! Bạn Đã Được Xóa Nợ",
            extract_v2_text(self.channel.send.await_args.kwargs["view"]),
        )
        audit_channel.send.assert_awaited_once()
        self.assertIn(
            "Đã xóa nợ",
            extract_v2_text(audit_channel.send.await_args.kwargs["view"]),
        )

        # 4. Bot Admin is blocked from granting inf / infinity / vô cực (WARNING V2 card)
        for inf_token in ("inf", "infinity", "vocuc"):
            inf_ctx = self._ctx(bot_admin)
            await self.econ.setbal.callback(
                self.econ, inf_ctx, self.alice, inf_token, "set"
            )
            inf_view = inf_ctx.send.await_args.kwargs["view"]
            inf_accent = getattr(
                inf_view.children[0].accent_color,
                "value",
                inf_view.children[0].accent_color,
            )
            self.assertEqual(inf_accent, int(V2Palette.WARNING))
            self.assertIn(
                "Chỉ Owner BOT hoặc Owner Server mới có quyền cấp chế độ tiền vô cực (inf).",
                extract_v2_text(inf_view),
            )
            self.assertFalse(
                (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).infinite_balance
            )

        # 5. Bot Admin is blocked from modifying/indebting Owner BOT & Owner Server (DANGER V2 card)
        for owner_target in (self.bot_owner, self.guild_owner):
            await self.bot.db.save(
                UserEconomy(self.guild.id, owner_target.id, wallet=5000)
            )
            deny_ctx = self._ctx(bot_admin)
            await self.econ.setbal.callback(
                self.econ, deny_ctx, owner_target, "-99999", "set"
            )
            deny_view = deny_ctx.send.await_args.kwargs["view"]
            deny_accent = getattr(
                deny_view.children[0].accent_color,
                "value",
                deny_view.children[0].accent_color,
            )
            self.assertEqual(deny_accent, int(V2Palette.DANGER))
            self.assertIn(
                "Admin không thể chỉnh số dư hoặc ghi nợ tài khoản của Owner.",
                extract_v2_text(deny_view),
            )
            self.assertEqual(
                (await self.bot.db.get(UserEconomy, self.guild.id, owner_target.id)).wallet,
                5000,
            )

        # 6. Bot Admin is blocked from modifying an account with infinite_balance=True
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.bob.id, wallet=0, infinite_balance=True)
        )
        inf_target_ctx = self._ctx(bot_admin)
        await self.econ.setbal.callback(
            self.econ, inf_target_ctx, self.bob, "100", "set"
        )
        inf_target_view = inf_target_ctx.send.await_args.kwargs["view"]
        inf_target_accent = getattr(
            inf_target_view.children[0].accent_color,
            "value",
            inf_target_view.children[0].accent_color,
        )
        self.assertEqual(inf_target_accent, int(V2Palette.DANGER))
        self.assertTrue(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.bob.id)).infinite_balance
        )

        # 7. Owner BOT and Owner Server retain unrestricted /setbal access (inf + debt + clearing inf)
        await self.econ.setbal.callback(
            self.econ, self._ctx(self.bot_owner), self.alice, "inf", "set"
        )
        self.assertTrue(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).infinite_balance
        )
        await self.econ.setbal.callback(
            self.econ, self._ctx(self.guild_owner), self.bob, "-2500", "set"
        )
        bob_after = await self.bot.db.get(UserEconomy, self.guild.id, self.bob.id)
        self.assertFalse(bob_after.infinite_balance)
        self.assertEqual(bob_after.wallet, -2500)


if __name__ == "__main__":
    unittest.main()
