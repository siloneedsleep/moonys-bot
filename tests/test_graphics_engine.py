from __future__ import annotations

import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands
from PIL import Image

from bot.config import Settings
from bot.database.models import CoupleData, UserEconomy, UserLevelData, UserZooData
from bot.main import Moonys
from bot.ui.v2_factory import extract_v2_text
from bot.utils.graphics_engine import (
    render_marriage_certificate,
    render_profile_card,
    render_rank_card,
)


class GraphicsAndProfileTests(unittest.IsolatedAsyncioTestCase):
    def test_renderers_dimensions_diacritics_and_none_avatars(self) -> None:
        rank_png = render_rank_card(
            "Nguyễn Minh Ánh ✦",
            None,
            rank=1,
            level=12,
            current=450,
            needed=1000,
            messages=320,
            minutes=185,
            accent="#C8B6FF",
            status="online",
            booster=True,
        )
        with Image.open(BytesIO(rank_png)) as img_r:
            self.assertEqual(img_r.size, (934, 282))

        cert_png = render_marriage_certificate(
            "Trần Bảo Ngọc",
            "Lê Hoàng Phúc",
            None,
            b"not-an-image",
            married_at=1_760_000_000,
            cert_id=888999,
            love_points=250,
            streak=14,
            home_tier=3,
            guild_name="Moonys Việt Nam",
            lang="vi",
        )
        with Image.open(BytesIO(cert_png)) as img_c:
            self.assertEqual(img_c.size, (1000, 420))

        profile_png = render_profile_card(
            "Đặng Thu Thảo",
            None,
            role_badge="Hội Đồng Quản Trị",
            rank=2,
            chat_level=15,
            chat_xp_current=600,
            chat_xp_needed=1200,
            messages=1500,
            voice_minutes=420,
            wallet=125_000,
            bank=300_000,
            econ_level=8,
            daily_streak=21,
            zoo_points=450,
            cookies=19,
            partner_name="Lê Hoàng Phúc",
            accent="#FF6B8B",
            status="dnd",
            booster=True,
            lang="vi",
        )
        with Image.open(BytesIO(profile_png)) as img_p:
            self.assertEqual(img_p.size, (960, 480))

    async def test_profile_command_aliases_v2_and_attachment(self) -> None:
        bot = Moonys(
            Settings("offline", "m!", "", "test", Path(":memory:"), None, owner_id=1234)
        )
        await bot.__aenter__()
        self.addAsyncCleanup(bot.__aexit__, None, None, None)
        with patch.object(bot.tree, "sync", AsyncMock(return_value=[])):
            await bot.setup_hook()

        prof_cmd = bot.get_command("profile")
        self.assertIsNotNone(prof_cmd)
        self.assertIs(bot.get_command("pf"), prof_cmd)
        self.assertIsNotNone(bot.tree.get_command("profile"))

        guild = MagicMock(spec=discord.Guild, id=100, owner_id=909)
        guild.name = "Moonys Server"
        member = MagicMock(spec=discord.Member, id=41, bot=False, mention="<@41>")
        member.display_name = "Thảo Moonys"
        member.guild = guild
        member.roles = []
        member.status = discord.Status.online
        member.premium_since = None
        member.display_avatar = MagicMock(url="https://cdn.discordapp.com/embed/avatars/0.png")
        guild.get_member.side_effect = lambda uid: member if uid == 41 else None

        await bot.db.save(
            UserEconomy(100, 41, wallet=50_000, bank=25_000, level=5, daily_streak=7, cookies_received=3, couple=555)
        )
        await bot.db.save(UserLevelData(100, 41, xp=500, total_messages=42, voice_minutes=120))
        await bot.db.save(UserZooData(100, 41, zoo_points=88))
        await bot.db.save(CoupleData(100, 555, partners=[41, 42], love_points=90))

        ctx = MagicMock(spec=commands.Context)
        ctx.bot = bot
        ctx.guild = guild
        ctx.author = member
        ctx.interaction = None
        ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))

        cog = bot.get_cog("FunSocial")
        assert cog is not None
        await cog.profile.callback(cog, ctx, None)
        ctx.send.assert_awaited_once()
        kwargs = ctx.send.await_args.kwargs
        self.assertIsInstance(kwargs["view"], discord.ui.LayoutView)
        self.assertEqual(
            kwargs["allowed_mentions"].to_dict(),
            discord.AllowedMentions.none().to_dict(),
        )
        self.assertEqual(len(kwargs["files"]), 1)
        self.assertEqual(kwargs["files"][0].filename, "profile.png")
        text = extract_v2_text(kwargs["view"])
        self.assertIn("50,000 MC", text)
        self.assertIn("<@42>", text)
