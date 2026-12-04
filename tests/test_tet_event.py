from __future__ import annotations

import json
import random
import re
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands
from PIL import Image

from bot.cogs.giveaway import resolve_giveaway_preset
from bot.cogs.help import CORE_CATEGORIES, can_view_command, discover_commands
from bot.cogs.leveling import Leveling
from bot.cogs.tet import BauCuaTable, Tet
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.adapter import get_user_tet_buff, open_repository
from bot.database.models import (
    GuildConfig,
    LevelingConfig,
    LixiEnvelope,
    UserEconomy,
    UserLevelData,
    UserTetData,
    built_in_giveaway_presets,
)
from bot.economy.engine import add_wallet_cash, apply_xp_gain
from bot.main import Moonys
from bot.ui.tet_v2 import (
    LixiClaimButton,
    TetConfigView,
    TetLeaderboardView,
    calculate_baucua_payout,
    split_lixi_share,
)
from bot.ui.v2_factory import ComponentV2Factory, V2Palette, extract_v2_text
from bot.utils.discord_io import Problem, RankDenied
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.rank_card import render_rank_card

PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")


class TetEventUnitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "tet.db"
        self.settings = Settings(
            "offline", "m!", "", "test", self.db_path, None, owner_id=1234
        )
        self.bot = Moonys(self.settings)
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(return_value=False)

        self.guild = MagicMock(
            spec=discord.Guild,
            id=ALLOWED_GUILD_ID,
            owner_id=909,
            icon=None,
        )
        self.guild.name = "Moonys Xuân Đinh Mùi"
        self.channel = MagicMock(
            spec=discord.TextChannel,
            id=301,
            guild=self.guild,
        )
        self.channel.send = AsyncMock(return_value=MagicMock(id=777001, edit=AsyncMock()))
        self.partial_msg = MagicMock(edit=AsyncMock())
        self.channel.get_partial_message.return_value = self.partial_msg
        self.guild.get_channel.side_effect = (
            lambda cid: self.channel if cid == 301 else None
        )
        self.bot.get_guild = MagicMock(
            side_effect=lambda gid: self.guild if gid == ALLOWED_GUILD_ID else None
        )

        self.cog = self.bot.cog(Tet)

    def _member(self, uid: int, name: str = "Member") -> MagicMock:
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
        sent_msg = MagicMock(id=888001, edit=AsyncMock())
        ctx.send = AsyncMock(return_value=sent_msg)
        return ctx

    async def _seed_wallet(self, user_id: int, amount: int) -> None:
        async def _put(tx):
            w = await tx.get(UserEconomy, self.guild.id, user_id)
            add_wallet_cash(w, amount)
            await tx.put(w)

        await self.bot.db.mutate(self.guild.id, (user_id,), _put)

    async def test_palette_rank_card_and_giveaway_tet_preset(self) -> None:
        self.assertEqual(int(V2Palette.TET_RED), 0xD92B2B)
        self.assertEqual(int(V2Palette.TET_GOLD), 0xF5B700)
        self.assertEqual(ComponentV2Factory.TET_RED, 0xD92B2B)
        self.assertEqual(ComponentV2Factory.TET_GOLD, 0xF5B700)
        self.assertEqual(Tone.TET_RED.value, 0xD92B2B)
        self.assertEqual(Tone.TET_GOLD.value, 0xF5B700)
        self.assertEqual(EmbedFactory.TET_RED, 0xD92B2B)
        self.assertEqual(EmbedFactory.TET_GOLD, 0xF5B700)

        presets = built_in_giveaway_presets()
        self.assertIn("tet", presets)
        tet_tpl = presets["tet"]
        self.assertIn("TẾT GIVEAWAY 2027", tet_tpl.outside_text_active)
        self.assertEqual(tet_tpl.embed_color, "#D92B2B")
        self.assertIn("🏮", tet_tpl.host_line)

        key, resolved = resolve_giveaway_preset(
            GuildConfig(self.guild.id), "vi", "tet"
        )
        self.assertEqual(key, "tet")
        self.assertEqual(resolved.embed_color, "#D92B2B")

        png_bytes = render_rank_card(
            "Xuân Đinh Mùi",
            b"",
            1,
            25,
            450,
            1000,
            120,
            60,
            "#C8B6FF",
            "online",
            "vi",
            seasonal_theme="tet",
        )
        self.assertGreater(len(png_bytes), 1000)
        with Image.open(BytesIO(png_bytes)) as img:
            self.assertEqual(img.format, "PNG")
            self.assertEqual(img.size, (934, 282))

        # Verify tet_theme_enabled takes priority over winter_theme_enabled in /rank
        await self.bot.db.update_tet_config(self.guild.id, tet_theme_enabled=True)
        await self.bot.db.update_winter_config(self.guild.id, winter_theme_enabled=True)
        lvl_cog = self.bot.cog(Leveling)
        member = self._member(501, "Mai Vàng")
        self.guild.get_member.return_value = member
        rank_ctx = self._ctx(member)
        await lvl_cog.rank.callback(lvl_cog, rank_ctx, member=member)
        sent_view = rank_ctx.send.await_args.kwargs["view"]
        accent_raw = sent_view.children[0].accent_color
        accent_val = getattr(accent_raw, "value", accent_raw)
        self.assertEqual(accent_val, 0xD92B2B)

    async def test_sqlite_tet_models_roundtrip(self) -> None:
        repo = await open_repository(self.settings)
        try:
            cfg = await repo.get_tet_config(self.guild.id)
            self.assertTrue(cfg.enabled)
            self.assertFalse(cfg.tet_theme_enabled)
            self.assertEqual(cfg.baucua_min_bet, 100)
            self.assertEqual(cfg.baucua_max_bet, 50_000)

            updated = await repo.update_tet_config(
                self.guild.id,
                tet_theme_enabled=True,
                baucua_min_bet=200,
                baucua_max_bet=100_000,
                announcement_channel_id=301,
            )
            self.assertTrue(updated.tet_theme_enabled)
            self.assertEqual(updated.baucua_min_bet, 200)
            self.assertEqual(updated.baucua_max_bet, 100_000)

            u_tet = UserTetData(
                guild_id=self.guild.id,
                id=42,
                last_fortune_date="2027-02-06",
                active_buff_type="xp_boost",
                active_buff_percent=22,
                active_buff_until=2_000_000_000.0,
                lixi_sent_total=5000,
                baucua_wins=3,
                baucua_net_profit=1500,
            )
            await repo.upsert_user_tet_data(u_tet)
            loaded = await repo.get_user_tet_data(self.guild.id, 42)
            self.assertEqual(loaded.active_buff_type, "xp_boost")
            self.assertEqual(loaded.active_buff_percent, 22)
            self.assertEqual(loaded.lixi_sent_total, 5000)
            self.assertEqual(loaded.baucua_net_profit, 1500)

            env = LixiEnvelope(
                guild_id=self.guild.id,
                envelope_id="a1b2c3d4e5",
                channel_id=301,
                sender_id=42,
                total_amount=1000,
                remaining_amount=1000,
                max_claims=4,
                note="Chúc mừng năm mới",
                expires_at=1500.0,
            )
            await repo.create_lixi_envelope(env)
            due = await repo.due_lixi_envelopes(1600.0)
            self.assertEqual(len(due), 1)
            self.assertEqual(due[0].envelope_id, "a1b2c3d4e5")
        finally:
            await repo.close()

    async def test_baucua_table_locks_payout_math_and_settlement(self) -> None:
        self.assertEqual(calculate_baucua_payout(1000, 0), 0)
        self.assertEqual(calculate_baucua_payout(1000, 1), 2000)
        self.assertEqual(calculate_baucua_payout(1000, 2), 3000)
        self.assertEqual(calculate_baucua_payout(1000, 3), 4000)

        now = 1_770_000_000.0
        self.cog.clock = lambda: now
        p1 = self._member(101, "PlayerOne")
        p2 = self._member(102, "PlayerTwo")
        await self._seed_wallet(101, 10_000)
        await self._seed_wallet(102, 10_000)

        ctx1 = self._ctx(p1)
        with patch("asyncio.create_task", side_effect=lambda coro: (coro.close(), MagicMock())[1]):
            await self.cog.baucua.callback(self.cog, ctx1, bet=1000)
            # Second active table in same channel is rejected
            with self.assertRaises(Problem) as dup_err:
                await self.cog.baucua.callback(self.cog, ctx1, bet=500)
            self.assertEqual(dup_err.exception.key, "tet.err.baucua_active_channel")

        table: BauCuaTable = self.cog._active_tables[(self.guild.id, self.channel.id)]
        # Player 1 bets 1000 on "bau" (will match 2 dice -> 3000 payout, +2000 profit)
        stake1, total1, bal1 = await self.cog.place_baucua_bet(
            self.guild.id, self.channel.id, 101, "bau", 1000
        )
        self.assertEqual((stake1, total1, bal1), (1000, 1000, 9000))

        # Exceeding baucua_max_bet (50,000) per player per round is blocked
        with self.assertRaises(Problem) as cap_err:
            await self.cog.place_baucua_bet(
                self.guild.id, self.channel.id, 101, "cua", 50_000
            )
        self.assertEqual(cap_err.exception.key, "tet.err.baucua_user_cap")

        # Player 2 bets 2000 on "nai" (0 matches -> 0 payout, -2000 net)
        await self.cog.place_baucua_bet(
            self.guild.id, self.channel.id, p2.id, "nai", 2000
        )

        settlement = await self.cog.settle_baucua_table(
            table, forced_roll=("bau", "bau", "tom")
        )
        self.assertIsNotNone(settlement)
        assert settlement is not None
        self.assertEqual(settlement.total_pot, 3000)

        w1 = await self.bot.db.get(UserEconomy, self.guild.id, 101)
        w2 = await self.bot.db.get(UserEconomy, self.guild.id, 102)
        self.assertEqual(w1.wallet, 12_000)
        self.assertEqual(w2.wallet, 8_000)

        t1 = await self.bot.db.get_user_tet_data(self.guild.id, 101)
        t2 = await self.bot.db.get_user_tet_data(self.guild.id, 102)
        self.assertEqual(t1.baucua_wins, 1)
        self.assertEqual(t1.baucua_net_profit, 2000)
        self.assertEqual(t2.baucua_wins, 0)
        self.assertEqual(t2.baucua_net_profit, -2000)

    async def test_lixi_fair_split_anti_abuse_and_expiry_refund(self) -> None:
        rng = random.Random(2027)
        rem = 1000
        shares = []
        for slots_left in range(5, 0, -1):
            s = split_lixi_share(rem, slots_left, rng)
            self.assertGreaterEqual(s, 1)
            shares.append(s)
            rem -= s
        self.assertEqual(rem, 0)
        self.assertEqual(sum(shares), 1000)

        now = 1_770_100_000.0
        self.cog.clock = lambda: now
        sender = self._member(201, "Đại Gia")
        c1 = self._member(202, "Người Nhận 1")
        c2 = self._member(203, "Người Nhận 2")
        await self._seed_wallet(201, 5000)

        ctx = self._ctx(sender)
        # Below 50 MC per slot is rejected
        with self.assertRaises(Problem) as min_err:
            await self.cog.lixi.callback(self.cog, ctx, 80, 2, note="Test")
        self.assertEqual(min_err.exception.key, "tet.err.lixi_min_total")

        await self.cog.lixi.callback(
            self.cog, ctx, 1000, 2, note="An khang thịnh vượng"
        )
        sender_w = await self.bot.db.get(UserEconomy, self.guild.id, 201)
        self.assertEqual(sender_w.wallet, 4000)

        # Extract persistent custom_id from sent V2 view
        sent_view = ctx.send.await_args.kwargs["view"]
        btn_items = [
            item
            for item in sent_view.walk_children()
            if isinstance(item, LixiClaimButton)
        ]
        self.assertEqual(len(btn_items), 1)
        env_id = btn_items[0].envelope_id
        self.assertRegex(f"tet:lixi:{env_id}", r"^tet:lixi:[0-9a-f]{10}$")

        # Self-claim blocked
        with self.assertRaises(Problem) as self_err:
            await self.cog.claim_lixi_for_user(self.guild.id, env_id, 201)
        self.assertEqual(self_err.exception.key, "tet.err.lixi_self_claim")

        # Claimer 1 claims first share
        env_after_1, share_1, bal_c1 = await self.cog.claim_lixi_for_user(
            self.guild.id, env_id, c1.id
        )
        self.assertGreaterEqual(share_1, 1)
        self.assertLessEqual(share_1, 999)
        self.assertEqual(bal_c1, share_1)
        self.assertFalse(env_after_1.closed)

        # Duplicate claim blocked
        with self.assertRaises(Problem) as dup_err:
            await self.cog.claim_lixi_for_user(self.guild.id, env_id, c1.id)
        self.assertEqual(dup_err.exception.key, "tet.err.lixi_already_claimed")

        # Claimer 2 claims exact remaining amount -> envelope closes
        env_after_2, share_2, _ = await self.cog.claim_lixi_for_user(
            self.guild.id, env_id, c2.id
        )
        self.assertEqual(share_1 + share_2, 1000)
        self.assertEqual(env_after_2.remaining_amount, 0)
        self.assertTrue(env_after_2.closed)

        # Create a second envelope and advance clock past 10 minutes -> automatic refund!
        await self.cog.lixi.callback(self.cog, ctx, 600, 3, note="Lộc hết hạn")
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 201)).wallet,
            3400,
        )
        now += 605.0
        refunded = await self.cog.refund_due_lixi_envelopes(now=now)
        self.assertEqual(refunded, 1)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, self.guild.id, 201)).wallet,
            4000,
        )
        sender_tet = await self.bot.db.get_user_tet_data(self.guild.id, 201)
        self.assertEqual(sender_tet.lixi_sent_total, 1000)

    async def test_gieoque_vn_midnight_gemini_ai_fallback_and_gameplay_buffs(self) -> None:
        # 2027-02-06 10:00:00 Asia/Ho_Chi_Minh (UTC+7) -> 2027-02-06 03:00:00 UTC
        now = 1_801_882_800.0
        self.cog.clock = lambda: now
        seeker = self._member(305, "Tín Chủ")

        # 1. Test fallback fortune bank when Gemini pool has 0 keys
        self.assertEqual(self.bot.gemini_pool.total_keys, 0)
        reading = await self.cog.draw_fortune_for_user(
            self.guild.id, seeker, lang="vi"
        )
        self.assertFalse(reading.ai_generated)
        self.assertIn(reading.buff_type, ("xp_boost", "work_boost"))
        self.assertTrue(15 <= reading.buff_percent <= 25)
        self.assertTrue(reading.tai_loc and reading.tinh_duyen and reading.loi_khuyen)

        # Drawing again before 00:00 VN is rejected
        with self.assertRaises(Problem) as cd_err:
            await self.cog.draw_fortune_for_user(self.guild.id, seeker, lang="vi")
        self.assertEqual(cd_err.exception.key, "tet.err.fortune_cooldown")

        # 2. Advance past 00:00 Asia/Ho_Chi_Minh and test Gemini AI JSON fortune
        now += 86_400.0
        ai_json = json.dumps(
            {
                "tai_loc": "Vàng bạc đầy kho, buôn may bán đắt.",
                "tinh_duyen": "Duyên lành hội ngộ đầu xuân.",
                "loi_khuyen": "Giữ tâm an lạc, hành thiện tích đức.",
            }
        )
        with (
            patch.object(
                type(self.bot.gemini_pool),
                "total_keys",
                new_callable=lambda: property(lambda _self: 1),
            ),
            patch.object(
                self.bot.gemini_pool,
                "execute",
                AsyncMock(
                    return_value={
                        "candidates": [{"content": {"parts": [{"text": ai_json}]}}]
                    }
                ),
            ),
        ):
            ai_reading = await self.cog.draw_fortune_for_user(
                self.guild.id, seeker, lang="vi"
            )
        self.assertTrue(ai_reading.ai_generated)
        self.assertIn("Vàng bạc đầy kho", ai_reading.tai_loc)

        # 3. Verify 12h work_boost increases /work payout & xp_boost increases XP
        await self.bot.db.upsert_user_tet_data(
            UserTetData(
                guild_id=self.guild.id,
                id=seeker.id,
                last_fortune_date="2027-02-07",
                active_buff_type="work_boost",
                active_buff_percent=25,
                active_buff_until=now + 3600.0,
            )
        )
        self.assertEqual(
            await get_user_tet_buff(
                self.bot.db, self.guild.id, seeker.id, "work_boost", now
            ),
            25,
        )
        self.bot.ledger.clock = lambda: now
        with patch.object(self.bot.ledger.random, "randint", return_value=80):
            await self.bot.ledger.earn(self.guild.id, seeker.id, "work")
        w_after_work = await self.bot.db.get(UserEconomy, self.guild.id, seeker.id)
        # Base 80 + 25% Tet work_boost (20) = 100 MoonCoin!
        self.assertEqual(w_after_work.wallet, 100)

        await self.bot.db.upsert_user_tet_data(
            UserTetData(
                guild_id=self.guild.id,
                id=seeker.id,
                last_fortune_date="2027-02-07",
                active_buff_type="xp_boost",
                active_buff_percent=20,
                active_buff_until=now + 3600.0,
            )
        )

        async def _gain_econ_xp(tx):
            u = await tx.get(UserEconomy, self.guild.id, seeker.id)
            out = await apply_xp_gain(tx, u, 50, now=now, clamp_daily=False)
            await tx.put(u)
            return out.xp_added

        xp_added = await self.bot.db.mutate(
            self.guild.id, (seeker.id,), _gain_econ_xp
        )
        self.assertEqual(xp_added, 60)

        lvl_cog = self.bot.cog(Leveling)
        await lvl_cog.award(seeker, LevelingConfig(self.guild.id), 50, now=now)
        lvl_data = await self.bot.db.get(UserLevelData, self.guild.id, seeker.id)
        self.assertEqual(lvl_data.xp, 60)

    async def test_tettop_tetconfig_help_and_locale_parity(self) -> None:
        owner = self._member(909, "ServerOwner")
        outsider = self._member(404, "RegularMember")
        self.guild.get_member.side_effect = lambda uid: (
            owner if uid == 909 else outsider if uid == 404 else None
        )

        await self.bot.db.upsert_user_tet_data(
            UserTetData(
                guild_id=self.guild.id,
                id=909,
                lixi_sent_total=25_000,
                baucua_wins=4,
                baucua_net_profit=8_500,
            )
        )
        records = await self.bot.db.list_user_tet_data(self.guild.id)
        caller_tet = await self.bot.db.get_user_tet_data(self.guild.id, 909)
        top_view = TetLeaderboardView(
            author_id=909,
            guild=self.guild,
            records=records,
            caller_data=caller_tet,
            mode="lixi",
            lang="vi",
        )
        self.assertIn("25,000", extract_v2_text(top_view))
        top_view.mode = "baucua"
        top_view.rebuild()
        self.assertIn("+8,500", extract_v2_text(top_view))

        # /tetconfig restricted to Owner Server / Owner BOT
        denied_ctx = self._ctx(outsider)
        with self.assertRaises(RankDenied):
            for check in self.cog.tetconfig.checks:
                await check(denied_ctx)

        ok_ctx = self._ctx(owner)
        await self.cog.tetconfig.callback(self.cog, ok_ctx)
        cfg_view = ok_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(cfg_view, TetConfigView)

        # Help category & command discovery + Slash command ceiling <= 100
        self.assertLessEqual(len(self.bot.tree.get_commands()), 100)
        cat_keys = [spec.key for spec in CORE_CATEGORIES]
        self.assertIn("tet", cat_keys)
        discovered = discover_commands(self.bot)
        for cmd_name in ("baucua", "lixi", "gieoque", "tettop", "tetconfig"):
            self.assertIn(cmd_name, discovered)
            self.assertEqual(discovered[cmd_name].cog_name, "Tet")
        self.assertFalse(
            await can_view_command(self.bot, discovered["tetconfig"], outsider)
        )
        self.assertTrue(
            await can_view_command(self.bot, discovered["tetconfig"], owner)
        )

        # Locale 100% key and {placeholder} parity
        root = Path(__file__).resolve().parents[1] / "bot" / "locales"
        vi_map = json.loads((root / "vi.json").read_text(encoding="utf-8"))
        en_map = json.loads((root / "en.json").read_text(encoding="utf-8"))
        self.assertEqual(set(vi_map.keys()), set(en_map.keys()))
        for key, vi_val in vi_map.items():
            if key.startswith(("tet.", "help.cat.tet")):
                self.assertEqual(
                    set(PLACEHOLDER_RE.findall(vi_val)),
                    set(PLACEHOLDER_RE.findall(en_map[key])),
                    f"Placeholder mismatch in {key}",
                )


if __name__ == "__main__":
    unittest.main()
