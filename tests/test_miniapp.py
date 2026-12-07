from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.help import CORE_CATEGORIES, discover_commands
from bot.cogs.miniapp import MINIAPP_BASE_URL
from bot.config import Settings
from bot.database.models import UserEconomy
from bot.main import Moonys
from bot.ui.v2_factory import V2Palette, extract_v2_text
from bot.utils.debt_guard import enforce_debt_command_lock, is_command_allowed_in_debt
from bot.utils.i18n import load_locale


def _extract_link_buttons(view: discord.ui.LayoutView) -> list[discord.ui.Button[Any]]:
    return [
        item
        for item in view.walk_children()
        if isinstance(item, discord.ui.Button) and item.style == discord.ButtonStyle.link
    ]


class MiniAppCogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(Settings("offline", "m!", "", "test", Path(":memory:"), None))
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()

    def test_registration_help_mapping_locales_and_debt_allowlist(self) -> None:
        self.assertLessEqual(len(self.bot.tree.get_commands()), 100)
        discovered = discover_commands(self.bot)
        self.assertIn("miniapp", discovered)
        info = discovered["miniapp"]
        self.assertEqual(info.cog_name, "MiniApp")
        self.assertEqual(set(info.aliases), {"app", "activity", "web"})
        self.assertTrue(info.has_slash)
        self.assertTrue(info.has_prefix)

        utility_spec = next(spec for spec in CORE_CATEGORIES if spec.key == "utility")
        self.assertIn("MiniApp", utility_spec.cogs)

        for cmd_alias in ("miniapp", "app", "activity", "web"):
            self.assertTrue(is_command_allowed_in_debt(cmd_alias))

        vi_keys = set(load_locale("vi").keys())
        en_keys = set(load_locale("en").keys())
        self.assertEqual(vi_keys, en_keys)
        self.assertIn("miniapp.title", vi_keys)

    async def test_miniapp_renders_v2_card_and_allows_indebted_users(self) -> None:
        guild_id = 1516046884609720350
        user_id = 424242424242424242

        debtor = UserEconomy(guild_id=guild_id, id=user_id, wallet=-1250, balance=-1250, level=4, xp=120)
        await self.bot.db.save(debtor)

        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        guild.name = "Moonys Server"
        guild.owner_id = 999999999999999999
        guild.me = MagicMock(spec=discord.Member)

        author = MagicMock(spec=discord.Member)
        author.id = user_id
        author.mention = f"<@{user_id}>"
        author.display_name = "MoonDebtor"
        author.display_avatar = SimpleNamespace(url="https://cdn.discordapp.com/embed/avatars/0.png")
        author.voice = None

        sent_views: list[discord.ui.LayoutView] = []

        async def _capture_send(*_args: Any, **kwargs: Any) -> MagicMock:
            sent_views.append(kwargs["view"])
            return MagicMock(spec=discord.Message)

        ctx = MagicMock()
        ctx.bot = self.bot
        ctx.guild = guild
        ctx.author = author
        ctx.interaction = None
        ctx.command = self.bot.get_command("miniapp")
        ctx.send = AsyncMock(side_effect=_capture_send)

        await enforce_debt_command_lock(ctx)
        cog: Any = self.bot.get_cog("MiniApp")
        self.assertIsNotNone(cog)
        self.assertEqual(type(cog).__name__, "MiniApp")
        await cog.miniapp.callback(cog, ctx)

        self.assertEqual(len(sent_views), 1)
        view = sent_views[0]
        containers = [c for c in view.children if isinstance(c, discord.ui.Container)]
        self.assertEqual(len(containers), 1)
        raw_accent = containers[0].accent_colour
        accent_val = getattr(raw_accent, "value", raw_accent)
        self.assertEqual(accent_val, int(V2Palette.BRAND))

        text = extract_v2_text(view)
        self.assertIn("1,250", text)
        self.assertIn("Level 4", text)

        buttons = _extract_link_buttons(view)
        urls = [b.url for b in buttons]
        self.assertEqual(
            urls,
            [MINIAPP_BASE_URL, f"{MINIAPP_BASE_URL}/u/{user_id}"],
        )

    async def test_miniapp_includes_voice_activity_invite_and_handles_http_error(self) -> None:
        guild_id = 1516046884609720350
        user_id = 535353535353535353
        self.bot._connection.application_id = 123456789012345678

        voice_channel = MagicMock(spec=discord.VoiceChannel)
        perms = discord.Permissions(create_instant_invite=True)
        voice_channel.permissions_for = MagicMock(return_value=perms)
        voice_channel.create_invite = AsyncMock(
            return_value=SimpleNamespace(url="https://discord.gg/moonys-activity")
        )

        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        guild.name = "Moonys Voice"
        guild.me = MagicMock(spec=discord.Member)

        author = MagicMock(spec=discord.Member)
        author.id = user_id
        author.mention = f"<@{user_id}>"
        author.display_name = "VoicePlayer"
        author.display_avatar = SimpleNamespace(url="https://cdn.discordapp.com/embed/avatars/1.png")
        author.voice = SimpleNamespace(channel=voice_channel)

        sent_views: list[discord.ui.LayoutView] = []

        async def _capture_send(*_args: Any, **kwargs: Any) -> MagicMock:
            sent_views.append(kwargs["view"])
            return MagicMock(spec=discord.Message)

        ctx = MagicMock()
        ctx.bot = self.bot
        ctx.guild = guild
        ctx.author = author
        ctx.interaction = None
        ctx.send = AsyncMock(side_effect=_capture_send)

        cog: Any = self.bot.get_cog("MiniApp")
        self.assertIsNotNone(cog)
        await cog.miniapp.callback(cog, ctx)

        voice_channel.create_invite.assert_awaited_once_with(
            max_age=3600,
            target_type=discord.InviteTarget.embedded_application,
            target_application_id=123456789012345678,
            reason="Khởi chạy Moonys Mini App trong kênh thoại",
        )
        buttons = _extract_link_buttons(sent_views[-1])
        self.assertEqual(
            [b.url for b in buttons],
            [
                "https://discord.gg/moonys-activity",
                MINIAPP_BASE_URL,
                f"{MINIAPP_BASE_URL}/u/{user_id}",
            ],
        )

        # Graceful fallback if Activities are not enabled yet (HTTPException)
        resp = MagicMock()
        resp.status = 400
        resp.reason = "Bad Request"
        voice_channel.create_invite = AsyncMock(
            side_effect=discord.HTTPException(resp, "Activities not enabled")
        )
        await cog.miniapp.callback(cog, ctx)
        fallback_buttons = _extract_link_buttons(sent_views[-1])
        self.assertEqual(
            [b.url for b in fallback_buttons],
            [MINIAPP_BASE_URL, f"{MINIAPP_BASE_URL}/u/{user_id}"],
        )
