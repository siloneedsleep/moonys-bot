from __future__ import annotations

import asyncio
import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.admin import Admin
from bot.cogs.economy import Economy
from bot.cogs.help import can_view_command, discover_commands
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.models import UserEconomy, UserLevelData, UserWinterData
from bot.main import Moonys
from bot.ui.v2_factory import V2Palette, extract_v2_text
from bot.utils.debt_guard import DebtLockedError
from bot.utils.discord_io import RankDenied

PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")


class RedeemCodeSystemTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "redeem_codes.db"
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
        self.guild.name = "Moonys Giftcode HQ"
        self.channel = MagicMock(spec=discord.TextChannel, id=501, guild=self.guild)
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.channel.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=77001)
        )
        self.log_channel = MagicMock(spec=discord.TextChannel, id=502, guild=self.guild)
        self.log_channel.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=77002)
        )
        self.guild.get_channel.side_effect = lambda cid: (
            self.log_channel
            if cid == 502
            else (self.channel if cid == 501 else None)
        )
        await self.bot.db.configure(self.guild.id, logs=502)

        self.owner = self._member(self.guild_owner_id, "OwnerServer")
        self.alice = self._member(100000000000000201, "Alice")
        self.bob = self._member(100000000000000202, "Bob")
        self.charlie = self._member(100000000000000203, "Charlie")
        self.bot.get_guild = MagicMock(return_value=self.guild)

        self.admin_cog = self.bot.cog(Admin)
        self.econ_cog = self.bot.cog(Economy)
        self.now = 1_790_000_000.0
        self.bot.ledger.clock = lambda: self.now

    def _member(self, uid: int, name: str) -> MagicMock:
        m = MagicMock(spec=discord.Member, id=uid, bot=False, guild=self.guild)
        m.display_name = name
        m.mention = f"<@{uid}>"
        m.roles = []
        m.guild_permissions = discord.Permissions.none()
        return m

    def _ctx(self, author: MagicMock, *, slash: bool = False) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.channel
        ctx.author = author
        ctx.interaction = MagicMock(spec=discord.Interaction) if slash else None
        ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message, id=77010))
        return ctx

    async def test_admin_addcode_validation_listcodes_delcode_and_audit(self) -> None:
        # Regular member cannot run addcode
        with self.assertRaises(RankDenied):
            await self.admin_cog.addcode.callback(
                self.admin_cog, self._ctx(self.alice), "MOONYS2027", 1000, 5
            )

        # Validation: invalid format, zero rewards, invalid max_uses, invalid duration
        for args, expected_snippet in (
            (("ab", 100, 1, 0, 0, None, None), "3–32 ký tự"),
            (("BAD CODE!", 100, 1, 0, 0, None, None), "3–32 ký tự"),
            (("ZERO2027", 0, 1, 0, 0, None, None), "ít nhất một phần thưởng"),
            (("MAXERR", 100, -1, 0, 0, None, None), "`0` trở lên"),
            (("DURERR", 100, 1, 0, 0, "5s", None), "Thời hạn không hợp lệ"),
        ):
            ctx = self._ctx(self.owner, slash=True)
            await self.admin_cog.addcode.callback(
                self.admin_cog,
                ctx,
                args[0],
                args[1],
                args[2],
                args[3],
                args[4],
                args[5],
                note=args[6],
            )
            self.assertIn(
                expected_snippet,
                extract_v2_text(ctx.send.await_args.kwargs["view"]),
            )
            self.assertTrue(ctx.send.await_args.kwargs.get("ephemeral"))

        # Valid creation (lowercase auto-uppercased, with MoonCoin + XP + Snowflakes + duration + note)
        create_ctx = self._ctx(self.owner, slash=True)
        await self.admin_cog.addcode.callback(
            self.admin_cog,
            create_ctx,
            "moonys_2027",
            1500,
            2,
            250,
            40,
            "2h",
            note="Quà tri ân sự kiện Mùa Đông",
        )
        created_view = create_ctx.send.await_args.kwargs["view"]
        created_text = extract_v2_text(created_view)
        self.assertIn("MOONYS_2027", created_text)
        self.assertIn("1,500 MoonCoin", created_text)
        self.assertIn("250 EXP", created_text)
        self.assertIn("40 Bông Tuyết", created_text)
        self.assertIn("Quà tri ân sự kiện Mùa Đông", created_text)
        self.log_channel.send.assert_awaited_once()

        stored = await self.bot.db.get_redeem_code(self.guild.id, "moonys_2027")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.code, "MOONYS_2027")
        self.assertEqual((stored.mooncoin, stored.xp, stored.snowflakes), (1500, 250, 40))
        self.assertEqual(stored.max_uses, 2)
        self.assertAlmostEqual(stored.expires_at or 0.0, self.now + 7200.0)

        # Duplicate active code rejected
        dup_ctx = self._ctx(self.owner)
        await self.admin_cog.addcode.callback(
            self.admin_cog, dup_ctx, "MOONYS_2027", 500, 1
        )
        self.assertIn(
            "đã tồn tại", extract_v2_text(dup_ctx.send.await_args.kwargs["view"])
        )

        # /admin listcodes lists active code with remaining uses
        list_ctx = self._ctx(self.owner)
        await self.admin_cog.listcodes.callback(self.admin_cog, list_ctx)
        list_text = extract_v2_text(list_ctx.send.await_args.kwargs["view"])
        self.assertIn("MOONYS_2027", list_text)
        self.assertIn("0/2", list_text)

        # /admin delcode deactivates code cleanly and logs to audit channel
        del_ctx = self._ctx(self.owner)
        await self.admin_cog.delcode.callback(self.admin_cog, del_ctx, "moonys_2027")
        self.assertIn(
            "Đã vô hiệu hóa mã `MOONYS_2027`",
            extract_v2_text(del_ctx.send.await_args.kwargs["view"]),
        )
        self.assertEqual(
            await self.bot.db.list_redeem_codes(self.guild.id, active_only=True), []
        )

    async def test_redeem_rewards_atomic_limits_duplicate_and_expiry(self) -> None:
        # Create code with max_uses=2 and 1h duration
        await self.admin_cog.addcode.callback(
            self.admin_cog,
            self._ctx(self.owner),
            "WINTER_GIFT",
            1000,
            2,
            50,
            50,
            "1h",
            note="Mùa Đông 2026",
        )

        # 1) Alice redeems via prefix /redeem -> receives MoonCoin, Profile+Level XP, Snowflakes
        ctx_a = self._ctx(self.alice)
        await self.econ_cog.redeem.callback(self.econ_cog, ctx_a, "winter_gift")
        view_a = ctx_a.send.await_args.kwargs["view"]
        text_a = extract_v2_text(view_a)
        self.assertIn("Nhập Giftcode Thành Công", text_a)
        self.assertIn("WINTER_GIFT", text_a)
        self.assertIn("1,000 MoonCoin", text_a)
        self.assertIn("50 EXP", text_a)
        self.assertIn("50 Bông Tuyết", text_a)
        self.assertIn("1/2", text_a)

        alice_eco = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        alice_lvl = await self.bot.db.get(UserLevelData, self.guild.id, self.alice.id)
        alice_win = await self.bot.db.get(UserWinterData, self.guild.id, self.alice.id)
        self.assertEqual(alice_eco.wallet, 1000)
        self.assertEqual(alice_eco.xp, 50)
        self.assertEqual(alice_lvl.xp, 50)
        self.assertEqual(alice_win.snowflakes, 50)

        # 2) Alice tries to redeem the same code a second time -> blocked
        ctx_a2 = self._ctx(self.alice)
        await self.econ_cog.redeem.callback(self.econ_cog, ctx_a2, "WINTER_GIFT")
        self.assertIn(
            "đã nhập mã giftcode",
            extract_v2_text(ctx_a2.send.await_args.kwargs["view"]),
        )
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)).wallet,
            1000,
        )

        # 3) Concurrent race: Bob & Charlie both try to claim the last remaining slot (max_uses=2)
        res_b, res_c = await asyncio.gather(
            self.bot.db.redeem_code_atomic(
                self.guild.id, "WINTER_GIFT", self.bob.id, now=self.now
            ),
            self.bot.db.redeem_code_atomic(
                self.guild.id, "WINTER_GIFT", self.charlie.id, now=self.now
            ),
        )
        statuses = sorted([res_b[0], res_c[0]])
        self.assertEqual(statuses, ["exhausted", "ok"])

        # Subsequent claim via command shows exhausted DANGER card
        ctx_exhausted = self._ctx(self.charlie)
        await self.econ_cog.redeem.callback(self.econ_cog, ctx_exhausted, "WINTER_GIFT")
        ex_text = extract_v2_text(ctx_exhausted.send.await_args.kwargs["view"])
        self.assertTrue(
            "hết lượt sử dụng" in ex_text or "đã nhập mã giftcode" in ex_text
        )

        # 4) Expired code is rejected cleanly
        await self.admin_cog.addcode.callback(
            self.admin_cog, self._ctx(self.owner), "SHORT_CODE", 500, 5, 0, 0, "10m"
        )
        self.now += 700.0
        ctx_exp = self._ctx(self.alice)
        await self.econ_cog.redeem.callback(self.econ_cog, ctx_exp, "SHORT_CODE")
        self.assertIn(
            "đã hết hạn", extract_v2_text(ctx_exp.send.await_args.kwargs["view"])
        )

    async def test_high_max_uses_above_100k_and_unlimited_zero_max_uses(self) -> None:
        # 1) Arbitrary high max_uses > 100,000 (e.g. 500,000) succeeds without cap
        ctx_mega = self._ctx(self.owner, slash=True)
        await self.admin_cog.addcode.callback(
            self.admin_cog, ctx_mega, "MEGA_500K", 250, 500_000
        )
        mega_text = extract_v2_text(ctx_mega.send.await_args.kwargs["view"])
        self.assertIn("MEGA_500K", mega_text)
        self.assertIn("500,000", mega_text)

        stored_mega = await self.bot.db.get_redeem_code(self.guild.id, "MEGA_500K")
        self.assertIsNotNone(stored_mega)
        assert stored_mega is not None
        self.assertEqual(stored_mega.max_uses, 500_000)

        ctx_claim_mega = self._ctx(self.alice)
        await self.econ_cog.redeem.callback(
            self.econ_cog, ctx_claim_mega, "mega_500k"
        )
        self.assertIn(
            "499,999/500,000",
            extract_v2_text(ctx_claim_mega.send.await_args.kwargs["view"]),
        )

        # 2) max_uses == 0 means Unlimited uses (∞ Không giới hạn)
        ctx_inf = self._ctx(self.owner, slash=True)
        await self.admin_cog.addcode.callback(
            self.admin_cog, ctx_inf, "UNLIMITED_INF", 400, 0
        )
        inf_text = extract_v2_text(ctx_inf.send.await_args.kwargs["view"])
        self.assertIn("UNLIMITED_INF", inf_text)
        self.assertIn("∞ Không giới hạn", inf_text)

        stored_inf = await self.bot.db.get_redeem_code(self.guild.id, "UNLIMITED_INF")
        self.assertIsNotNone(stored_inf)
        assert stored_inf is not None
        self.assertEqual(stored_inf.max_uses, 0)

        for member in (self.alice, self.bob, self.charlie):
            claim_ctx = self._ctx(member)
            await self.econ_cog.redeem.callback(
                self.econ_cog, claim_ctx, "UNLIMITED_INF"
            )
            claim_text = extract_v2_text(claim_ctx.send.await_args.kwargs["view"])
            self.assertIn("Nhập Giftcode Thành Công", claim_text)
            self.assertIn("∞ Không giới hạn", claim_text)

        # Single-claim per user is still strictly enforced on unlimited codes
        dup_ctx = self._ctx(self.alice)
        await self.econ_cog.redeem.callback(self.econ_cog, dup_ctx, "UNLIMITED_INF")
        self.assertIn(
            "đã nhập mã giftcode",
            extract_v2_text(dup_ctx.send.await_args.kwargs["view"]),
        )

        # /admin listcodes displays unlimited summary cleanly
        list_ctx = self._ctx(self.owner)
        await self.admin_cog.listcodes.callback(self.admin_cog, list_ctx)
        list_text = extract_v2_text(list_ctx.send.await_args.kwargs["view"])
        self.assertIn("3/∞", list_text)
        self.assertIn("∞ Không giới hạn", list_text)

        # Expiration is still enforced on unlimited codes
        await self.admin_cog.addcode.callback(
            self.admin_cog, self._ctx(self.owner), "UNLIMITED_EXP", 300, 0, 0, 0, "10m"
        )
        self.now += 700.0
        exp_ctx = self._ctx(self.alice)
        await self.econ_cog.redeem.callback(self.econ_cog, exp_ctx, "UNLIMITED_EXP")
        self.assertIn(
            "đã hết hạn", extract_v2_text(exp_ctx.send.await_args.kwargs["view"])
        )

    async def test_indebted_user_can_redeem_and_triggers_debt_cleared_unlock(
        self,
    ) -> None:
        await self.admin_cog.addcode.callback(
            self.admin_cog, self._ctx(self.owner), "RELIEF800", 800, 10
        )
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.alice.id, wallet=-500)
        )
        self.channel.send.reset_mock()

        # Indebted Alice is blocked on /slots, but ALLOWED on /redeem (both Prefix & Slash)
        slots_cmd = self.bot.get_command("slots")
        redeem_cmd = self.bot.get_command("redeem")
        assert slots_cmd is not None and redeem_cmd is not None

        slots_ctx = self._ctx(self.alice)
        slots_ctx.command = slots_cmd
        with self.assertRaises(DebtLockedError):
            await slots_cmd.can_run(slots_ctx)

        redeem_check_ctx = self._ctx(self.alice)
        redeem_check_ctx.command = redeem_cmd
        self.assertTrue(await redeem_cmd.can_run(redeem_check_ctx))

        slash_inter = MagicMock(spec=discord.Interaction)
        slash_inter.client = self.bot
        slash_inter.guild_id = ALLOWED_GUILD_ID
        slash_inter.guild = self.guild
        slash_inter.channel = self.channel
        slash_inter.user = self.alice
        slash_inter.type = discord.InteractionType.application_command
        slash_inter.command = self.bot.tree.get_command("redeem")
        self.assertTrue(await self.bot.tree.interaction_check(slash_inter))

        # Redeem RELIEF800 (-500 + 800 = +300) -> clears debt & fires celebration card & unlocks /slots!
        redeem_ctx = self._ctx(self.alice)
        await self.econ_cog.redeem.callback(self.econ_cog, redeem_ctx, "relief800")

        alice_after = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        self.assertEqual(alice_after.wallet, 300)

        self.channel.send.assert_awaited_once()
        celeb_kw = self.channel.send.await_args.kwargs
        celeb_text = extract_v2_text(celeb_kw["view"])
        self.assertIn("Chúc Mừng! Bạn Đã Được Xóa Nợ", celeb_text)
        self.assertIn(f"<@{self.alice.id}>", celeb_text)
        self.assertIn("300 MoonCoin", celeb_text)
        self.assertTrue(celeb_kw["allowed_mentions"].users)
        celeb_accent = getattr(
            celeb_kw["view"].children[0].accent_color,
            "value",
            celeb_kw["view"].children[0].accent_color,
        )
        self.assertEqual(celeb_accent, int(V2Palette.SUCCESS))

        # Previously locked /slots is now immediately unlocked
        slots_ok_ctx = self._ctx(self.alice)
        slots_ok_ctx.command = slots_cmd
        self.assertTrue(await slots_cmd.can_run(slots_ok_ctx))

    async def test_slash_limit_zero_alias_collisions_help_and_locale_parity(
        self,
    ) -> None:
        slash_cmds = self.bot.tree.get_commands()
        self.assertLessEqual(len(slash_cmds), 100)
        self.assertIsNotNone(self.bot.tree.get_command("redeem"))
        admin_slash = self.bot.tree.get_command("admin")
        self.assertIsNotNone(admin_slash)
        for sub in ("addcode", "delcode", "listcodes"):
            self.assertIsNotNone(admin_slash.get_command(sub))

        # Prefix aliases resolve cleanly with zero collisions across entire bot
        redeem_cmd = self.bot.get_command("redeem")
        self.assertIsNotNone(redeem_cmd)
        for alias in ("giftcode", "nhapcode", "code"):
            self.assertIs(self.bot.get_command(alias), redeem_cmd)

        all_tokens = [
            tok.lower()
            for cmd in self.bot.commands
            for tok in (cmd.name, *cmd.aliases)
        ]
        self.assertEqual(len(all_tokens), len(set(all_tokens)))

        # Help discovery & permission visibility
        infos = discover_commands(self.bot)
        self.assertIn("redeem", infos)
        self.assertEqual(infos["redeem"].cog_name, "Economy")
        self.assertTrue(await can_view_command(self.bot, infos["redeem"], self.alice))
        for admin_sub in ("admin addcode", "admin delcode", "admin listcodes"):
            self.assertIn(admin_sub, infos)
            self.assertFalse(
                await can_view_command(self.bot, infos[admin_sub], self.alice)
            )
            self.assertTrue(
                await can_view_command(self.bot, infos[admin_sub], self.owner)
            )

        # Locale key & placeholder parity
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
