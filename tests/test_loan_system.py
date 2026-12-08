from __future__ import annotations

import json
import re
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.economy import Economy
from bot.cogs.fun_social import FunSocial
from bot.cogs.help import discover_commands
from bot.cogs.loan import (
    HO_CHI_MINH_TZ,
    Loan,
    LoanApplicationModal,
    LoanOpenModalView,
    LoanStatusView,
    parse_loan_amount,
    parse_loan_due_at,
)
from bot.config import (
    ALLOWED_GUILD_ID,
    DEFAULT_LOAN_REMINDER_CHANNEL_ID,
    Settings,
)
from bot.database.adapter import open_repository
from bot.database.models import UserEconomy, UserLoan
from bot.main import Moonys
from bot.ui.v2_factory import V2Palette, extract_v2_text
from bot.utils.debt_guard import (
    DebtLockedError,
    debt_notification_scope,
    is_command_allowed_in_overdue_loan,
)

PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")


class LoanSystemTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "loan_test.db"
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
        self.assertEqual(
            self.settings.loan_reminder_channel_id,
            1579511565865197701,
        )
        self.assertEqual(DEFAULT_LOAN_REMINDER_CHANNEL_ID, 1579511565865197701)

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
        self.guild.name = "Moonys Credit HQ"
        self.channel = MagicMock(
            spec=discord.TextChannel,
            id=401,
            guild=self.guild,
        )
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.channel.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=990002)
        )

        self.reminder_channel = MagicMock(
            spec=discord.TextChannel,
            id=DEFAULT_LOAN_REMINDER_CHANNEL_ID,
            guild=self.guild,
        )
        self.reminder_channel.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=990003)
        )

        def _get_channel(cid: int) -> MagicMock | None:
            if cid == self.channel.id:
                return self.channel
            if cid == DEFAULT_LOAN_REMINDER_CHANNEL_ID:
                return self.reminder_channel
            return None

        self.guild.get_channel.side_effect = _get_channel
        self.bot.get_channel = MagicMock(side_effect=_get_channel)

        self.alice = self._member(100000000000000201, "Alice")
        self.bob = self._member(100000000000000202, "Bob")
        self.guild_owner = self._member(self.guild_owner_id, "OwnerServer")
        self.members = {
            m.id: m for m in (self.alice, self.bob, self.guild_owner)
        }
        self.guild.get_member.side_effect = lambda uid: self.members.get(uid)
        self.bot.get_guild = MagicMock(return_value=self.guild)

        self.loan_cog = self.bot.cog(Loan)
        self.econ_cog = self.bot.cog(Economy)
        self.fun_social = self.bot.cog(FunSocial)
        # Fixed reference time: 2026-12-10 12:00:00 UTC+7
        self.now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=HO_CHI_MINH_TZ).timestamp()
        self.bot.ledger.clock = lambda: self.now

    def _member(self, uid: int, name: str) -> MagicMock:
        m = MagicMock(spec=discord.Member, id=uid, bot=False, guild=self.guild)
        m.name = name.lower()
        m.global_name = name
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
        m.send = AsyncMock(return_value=MagicMock(spec=discord.Message, id=990010))
        return m

    def _ctx(self, author: MagicMock, *, slash: bool = False) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.channel
        ctx.author = author
        if slash:
            ctx.interaction = self._inter(author, done=False)
        else:
            ctx.interaction = None
        sent_msg = MagicMock(spec=discord.Message, id=990001, edit=AsyncMock())
        ctx.send = AsyncMock(return_value=sent_msg)
        return ctx

    def _inter(self, user: MagicMock, *, done: bool = False) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild = self.guild
        inter.channel = self.channel
        inter.user = user
        inter.message = None
        inter.response.is_done.return_value = done
        inter.response.send_modal = AsyncMock()
        inter.response.send_message = AsyncMock()
        inter.response.edit_message = AsyncMock()
        inter.response.defer = AsyncMock()
        inter.edit_original_response = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    def test_amount_and_due_date_parsers_and_command_budget(self) -> None:
        self.assertLessEqual(len(self.bot.tree.get_commands()), 100)
        voan_cmd = self.bot.get_command("voan")
        self.assertIsNotNone(voan_cmd)
        assert voan_cmd is not None
        self.assertEqual(set(voan_cmd.aliases), {"vay", "loan", "vaytien"})
        discovered = discover_commands(self.bot)
        self.assertIn("voan", discovered)

        self.assertEqual(parse_loan_amount("1,000"), 1_000)
        self.assertEqual(parse_loan_amount("1.250.000"), 1_250_000)
        self.assertEqual(parse_loan_amount("500 000 MC"), 500_000)
        self.assertEqual(parse_loan_amount("50k"), 50_000)
        self.assertEqual(parse_loan_amount("2.5m"), 2_500_000)
        for bad_amt in ("999", "5,000,001", "-1000", "abc", ""):
            with self.assertRaises(ValueError):
                parse_loan_amount(bad_amt)

        self.assertAlmostEqual(
            parse_loan_due_at("24h", now=self.now), self.now + 86_400
        )
        self.assertAlmostEqual(
            parse_loan_due_at("3d", now=self.now), self.now + 3 * 86_400
        )
        self.assertAlmostEqual(
            parse_loan_due_at("7 ngày", now=self.now), self.now + 7 * 86_400
        )
        due_cal = parse_loan_due_at("15/12/2026", now=self.now)
        expected_cal = datetime(
            2026, 12, 15, 23, 59, 59, tzinfo=HO_CHI_MINH_TZ
        ).timestamp()
        self.assertAlmostEqual(due_cal, expected_cal)

        for bad_due in ("30m", "31d", "09/12/2026", "32/13/2026", "invalid"):
            with self.assertRaises(ValueError):
                parse_loan_due_at(bad_due, now=self.now)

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

    async def test_voan_creation_sqlite_persistence_and_early_repayment(self) -> None:
        # Prefix mvay sends V2 prompt card with [📝 Mở Form Vay Tiền] button
        p_ctx = self._ctx(self.alice, slash=False)
        await self.loan_cog.voan.callback(self.loan_cog, p_ctx)
        prompt_view = p_ctx.send.await_args.kwargs["view"]
        self.assertEqual(type(prompt_view).__name__, LoanOpenModalView.__name__)
        self.assertIn("Ngân Hàng Vay Vốn MoonCoin", extract_v2_text(prompt_view))
        buttons = [
            item
            for child in prompt_view.walk_children()
            if isinstance(child, discord.ui.Button)
            for item in (child,)
        ]
        self.assertEqual(buttons[0].label, "Mở Form Vay Tiền")

        # Slash /voan immediately sends LoanApplicationModal
        s_ctx = self._ctx(self.alice, slash=True)
        await self.loan_cog.voan.callback(self.loan_cog, s_ctx)
        assert s_ctx.interaction is not None
        s_ctx.interaction.response.send_modal.assert_awaited_once()
        modal = s_ctx.interaction.response.send_modal.await_args.args[0]
        self.assertEqual(type(modal).__name__, LoanApplicationModal.__name__)

        # Submit modal: borrow 200,000 MC due in 3d
        modal.amount_input._value = "200,000"
        modal.due_input._value = "3d"
        modal.reason_input._value = "Mua nhẫn cưới"
        submit_inter = self._inter(self.alice, done=False)
        await modal.on_submit(submit_inter)

        receipt_view = submit_inter.response.send_message.await_args.kwargs["view"]
        receipt_text = extract_v2_text(receipt_view)
        self.assertIn("+200,000 MoonCoin", receipt_text)
        self.assertIn("Mua nhẫn cưới", receipt_text)

        wallet_after = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        self.assertEqual(wallet_after.wallet, 200_000)

        # Verify SQLite persistence across reopening repository
        reopened = await open_repository(self.settings)
        try:
            persisted = await reopened.get_active_or_overdue_loan(
                self.guild.id, self.alice.id
            )
            self.assertIsNotNone(persisted)
            assert persisted is not None
            self.assertEqual(persisted.principal, 200_000)
            self.assertEqual(persisted.remaining, 200_000)
            self.assertEqual(persisted.status, "active")
            self.assertEqual(len(await reopened.list_open_loans()), 1)
        finally:
            await reopened.close()

        # Invoking /voan again while active shows LoanStatusView with [💳 Trả Nợ Ngay]
        st_ctx = self._ctx(self.alice, slash=False)
        await self.loan_cog.voan.callback(self.loan_cog, st_ctx)
        status_view = st_ctx.send.await_args.kwargs["view"]
        self.assertEqual(type(status_view).__name__, LoanStatusView.__name__)
        self.assertIn("200,000 MoonCoin", extract_v2_text(status_view))

        # Click [💳 Trả Nợ Ngay] -> deducts 200,000 MC and marks loan "repaid"
        repay_inter = self._inter(self.alice, done=False)
        await status_view.repay_now(repay_inter)
        repay_inter.response.edit_message.assert_awaited_once()
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            0,
        )
        self.assertIsNone(
            await self.bot.db.get_active_or_overdue_loan(self.guild.id, self.alice.id)
        )
        self.assertEqual(len(await self.bot.db.list_open_loans()), 0)

    async def test_24h_reminder_dm_first_and_fallback_channel_without_duplicates(
        self,
    ) -> None:
        # 1) Alice has DM open -> receives 24h warning via DM, NOT fallback channel, never double-sent
        await self.loan_cog.create_loan_atomic(
            guild_id=self.guild.id,
            user_id=self.alice.id,
            principal=50_000,
            due_at=self.now + 20 * 3_600,
            reason="Test DM",
            now=self.now,
        )
        await self.loan_cog.process_open_loans(now=self.now)
        self.alice.send.assert_awaited_once()
        self.reminder_channel.send.assert_not_awaited()
        alice_loan = await self.bot.db.get_active_or_overdue_loan(
            self.guild.id, self.alice.id
        )
        assert alice_loan is not None
        self.assertTrue(alice_loan.warned_24h)

        # Running watchdog again does NOT double-notify Alice
        await self.loan_cog.process_open_loans(now=self.now + 300)
        self.alice.send.assert_awaited_once()

        # 2) Bob blocks DMs (discord.Forbidden) -> falls back to channel 1579511565865197701 with <@bob.id> ping!
        self.bob.send = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(), "Cannot send messages to this user")
        )
        await self.loan_cog.create_loan_atomic(
            guild_id=self.guild.id,
            user_id=self.bob.id,
            principal=75_000,
            due_at=self.now + 12 * 3_600,
            reason="Test Fallback",
            now=self.now,
        )
        await self.loan_cog.process_open_loans(now=self.now)
        self.bob.send.assert_awaited_once()
        self.reminder_channel.send.assert_awaited_once()
        fb_kwargs = self.reminder_channel.send.await_args.kwargs
        self.assertEqual(fb_kwargs["content"], f"<@{self.bob.id}>")
        self.assertTrue(fb_kwargs["allowed_mentions"].users)
        self.assertIn("75,000 MoonCoin", fb_kwargs["embed"].description)

        # Running watchdog again does NOT double-notify Bob either
        await self.loan_cog.process_open_loans(now=self.now + 300)
        self.assertEqual(self.reminder_channel.send.await_count, 1)

    async def test_overdue_deadline_locks_bot_overrides_profile_and_auto_unlocks_on_repay(
        self,
    ) -> None:
        # Alice borrows 1,000 MC due in 2h, then spends 800 MC leaving only 200 MC in wallet
        _, created_loan, _ = await self.loan_cog.create_loan_atomic(
            guild_id=self.guild.id,
            user_id=self.alice.id,
            principal=1_000,
            due_at=self.now + 7_200,
            reason="Test Overdue",
            now=self.now,
        )
        assert created_loan is not None
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.alice.id, wallet=200)
        )
        self.alice.send = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(), "DMs disabled")
        )

        # Advance past deadline -> wallet becomes 200 - 1,000 = -800 MC, loan becomes "overdue"
        self.now += 7_500
        await self.loan_cog.process_open_loans(now=self.now)

        overdue_wallet = await self.bot.db.get(
            UserEconomy, self.guild.id, self.alice.id
        )
        self.assertEqual(overdue_wallet.wallet, -800)
        overdue_loan = await self.bot.db.get_active_or_overdue_loan(
            self.guild.id, self.alice.id
        )
        self.assertIsNotNone(overdue_loan)
        assert overdue_loan is not None
        self.assertEqual(overdue_loan.status, "overdue")
        self.reminder_channel.send.assert_awaited_once()
        self.assertEqual(
            self.reminder_channel.send.await_args.kwargs["content"],
            f"<@{self.alice.id}>",
        )

        # Strictly locked commands (including /bal, /voan, /give, /shop, /slots, /help) raise DebtLockedError
        for locked_cmd_name in ("bal", "voan", "give", "shop", "slots", "coinflip", "help"):
            self.assertFalse(is_command_allowed_in_overdue_loan(locked_cmd_name))
            cmd = self.bot.get_command(locked_cmd_name)
            assert cmd is not None
            locked_ctx = self._ctx(self.alice)
            locked_ctx.command = cmd
            with self.assertRaises(DebtLockedError, msg=f"{locked_cmd_name} must be locked"):
                await cmd.can_run(locked_ctx)

        # Allowed commands while overdue: profile (pf, p, hoso) and earning commands (work, daily, hunt, quests, redeem)
        for allowed_cmd_name in ("profile", "pf", "p", "hoso", "work", "daily", "hunt", "quests", "redeem"):
            self.assertTrue(is_command_allowed_in_overdue_loan(allowed_cmd_name))
            cmd = self.bot.get_command("profile" if allowed_cmd_name in {"pf", "p", "hoso"} else allowed_cmd_name)
            assert cmd is not None
            ok_ctx = self._ctx(self.alice)
            ok_ctx.command = cmd
            self.assertTrue(await cmd.can_run(ok_ctx))

        # /profile (and mp / mhoso) renders ONLY the DANGER debt-repayment notice (no PNG files, no level stats!)
        pf_ctx = self._ctx(self.alice)
        await self.fun_social.profile.callback(self.fun_social, pf_ctx, None)
        pf_kwargs = pf_ctx.send.await_args.kwargs
        self.assertIsNone(pf_kwargs.get("files"))
        pf_view = pf_kwargs["view"]
        pf_text = extract_v2_text(pf_view)
        self.assertIn("Tài Khoản Đang Bị Khóa Do Quá Hạn Trả Nợ", pf_text)
        self.assertIn("-800 MoonCoin 🔴 (Đang nợ)", pf_text)
        self.assertIn("/work", pf_text)
        pf_accent = getattr(
            pf_view.children[0].accent_color,
            "value",
            pf_view.children[0].accent_color,
        )
        self.assertEqual(pf_accent, int(V2Palette.DANGER))

        # Alice earns via /work (+100 MC -> -700 MC, still overdue) then /daily + credit (+750 MC -> +50 MC -> UNLOCKED!)
        self.channel.send.reset_mock()
        work_ctx = self._ctx(self.alice)
        with patch.object(self.bot.ledger.random, "randint", return_value=100):
            await self.econ_cog.work.callback(self.econ_cog, work_ctx)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            -700,
        )
        self.channel.send.assert_not_awaited()

        with debt_notification_scope(self.channel):
            _, debt_cleared = await self.bot.db.mutate(
                self.guild.id,
                (self.alice.id,),
                lambda tx: tx.apply_wallet_delta(
                    self.guild.id, self.alice.id, 750, reason="daily"
                ),
            )
        self.assertTrue(debt_cleared)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            50,
        )
        # Overdue loan automatically marked "repaid"
        self.assertIsNone(
            await self.bot.db.get_active_or_overdue_loan(self.guild.id, self.alice.id)
        )
        repaid_record = await self.bot.db.find(
            UserLoan, self.guild.id, created_loan.id
        )
        assert repaid_record is not None
        self.assertEqual(repaid_record.status, "repaid")
        self.assertEqual(repaid_record.remaining, 0)

        # Debt-cleared celebration card sent
        self.channel.send.assert_awaited_once()
        self.assertIn(
            "Chúc Mừng! Bạn Đã Được Xóa Nợ",
            extract_v2_text(self.channel.send.await_args.kwargs["view"]),
        )

        # All commands (/bal, /slots, /voan) AND normal /profile are immediately unlocked!
        for unlocked_name in ("bal", "slots", "voan", "shop"):
            cmd = self.bot.get_command(unlocked_name)
            assert cmd is not None
            u_ctx = self._ctx(self.alice)
            u_ctx.command = cmd
            self.assertTrue(await cmd.can_run(u_ctx))

        normal_pf_ctx = self._ctx(self.alice)
        await self.fun_social.profile.callback(self.fun_social, normal_pf_ctx, None)
        normal_pf_text = extract_v2_text(normal_pf_ctx.send.await_args.kwargs["view"])
        self.assertNotIn("Tài Khoản Đang Bị Khóa Do Quá Hạn Trả Nợ", normal_pf_text)
        self.assertIn("Alice", normal_pf_text)


if __name__ == "__main__":
    unittest.main()
