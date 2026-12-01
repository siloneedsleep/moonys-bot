from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
from discord.ext import commands

from bot.cogs.help import CORE_CATEGORIES, discover_commands, format_syntax
from bot.config import Settings
from bot.main import Moonys
from bot.utils.security_helpers import DEFAULT_BOT_OWNER_ID


def _user_data(uid: int, *, bot: bool = False) -> dict[str, str | bool | None]:
    return {
        "id": str(uid),
        "username": f"user{uid}",
        "discriminator": "0",
        "avatar": "deadbeef" if not bot else "botavatar123",
        "bot": bot,
    }


class OwnerInfoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test",
                Path(":memory:"),
                None,
                owner_id=DEFAULT_BOT_OWNER_ID,
            )
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot._connection.user = discord.ClientUser(
            state=self.bot._connection, data=_user_data(500, bot=True)
        )
        assignments = {500: [109], DEFAULT_BOT_OWNER_ID: [101], 41: [102]}
        self.guild = discord.Guild(
            state=self.bot._connection,
            data={
                "id": "100",
                "name": "Moonys Community",
                "owner_id": str(DEFAULT_BOT_OWNER_ID),
                "icon": "guildicon123",
                "banner": "guildbanner123",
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
                    {"id": "101", "position": 6, "name": "Owner", "permissions": "0"},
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
                    }
                ],
            },
        )

    def _make_ctx(self, author: discord.Member) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.guild.get_channel(201)
        ctx.author = author
        ctx.interaction = None
        ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
        return ctx

    def _make_fake_owner(
        self,
        owner_id: int = DEFAULT_BOT_OWNER_ID,
        *,
        banner_url: str | None = "https://cdn.discordapp.com/banners/914831312295165982/royal.png",
    ) -> MagicMock:
        user = MagicMock(spec=discord.User)
        user.id = owner_id
        user.name = "siloneedsleep"
        user.display_name = "Silo"
        user.created_at = datetime(2021, 11, 28, 12, 0, tzinfo=UTC)
        user.display_avatar = MagicMock(
            url="https://cdn.discordapp.com/avatars/914831312295165982/avatar.png"
        )
        user.banner = MagicMock(url=banner_url) if banner_url else None
        return user

    async def test_ownerinfo_command_aliases_prefix_and_help_registration(self) -> None:
        cmd = self.bot.get_command("ownerinfo")
        app_cmd = self.bot.tree.get_command("ownerinfo")
        self.assertIsNotNone(cmd)
        self.assertIsNotNone(app_cmd)
        assert cmd is not None
        self.assertEqual(tuple(cmd.aliases), ("oi", "owner", "dev", "tacgia"))
        for alias in ("oi", "owner", "dev", "tacgia"):
            self.assertIs(self.bot.get_command(alias), cmd)

        # Discord 100 global slash command cap preserved
        self.assertLessEqual(len(self.bot.tree.get_commands()), 100)

        # Compact "m" and "m!" prefix resolution
        def _msg(content: str) -> MagicMock:
            msg = MagicMock(spec=discord.Message)
            msg.content = content
            msg.author = self.guild.get_member(41)
            msg.guild = self.guild
            msg.channel = self.guild.get_channel(201)
            return msg

        for raw in ("moi", "m!oi", "mowner", "mdev", "mtacgia", "m!ownerinfo"):
            ctx = await self.bot.get_context(_msg(raw))
            self.assertIsNotNone(ctx.command, f"Failed to resolve {raw}")
            assert ctx.command is not None
            self.assertEqual(ctx.command.qualified_name, "ownerinfo")

        # Registered under Utility category in /help with compact "moi"
        discovered = discover_commands(self.bot)
        self.assertIn("ownerinfo", discovered)
        info = discovered["ownerinfo"]
        self.assertEqual(info.cog_name, "Utility")
        self.assertTrue(info.has_slash)
        self.assertTrue(info.has_prefix)
        self.assertEqual(info.rank, "")
        syntax = format_syntax(info, "m!", lang="vi")
        self.assertIn("`/ownerinfo`", syntax)
        self.assertIn("`moi`", syntax)
        util_spec = next(c for c in CORE_CATEGORIES if c.key == "utility")
        self.assertIn(info.cog_name, util_spec.cogs)

    async def test_ownerinfo_embed_fields_buttons_cache_and_presence(self) -> None:
        util_cog = self.bot.get_cog("Utility")
        assert util_cog is not None
        requester = self.guild.get_member(41)
        owner_member = self.guild.get_member(DEFAULT_BOT_OWNER_ID)
        assert requester is not None and owner_member is not None

        fake_owner = self._make_fake_owner()
        fetch_mock = AsyncMock(return_value=fake_owner)

        with (
            patch.object(self.bot, "fetch_user", fetch_mock),
            patch.object(
                discord.Member,
                "status",
                new_callable=PropertyMock,
                return_value=discord.Status.online,
            ),
        ):
            ctx = self._make_ctx(requester)
            await util_cog.ownerinfo.callback(util_cog, ctx)
            fetch_mock.assert_awaited_once_with(DEFAULT_BOT_OWNER_ID)

            # Second call within 5 minutes uses TTL cache without refetching
            ctx2 = self._make_ctx(requester)
            await util_cog.ownerinfo.callback(util_cog, ctx2)
            fetch_mock.assert_awaited_once()

        kwargs = ctx.send.await_args.kwargs
        embed: discord.Embed = kwargs["embed"]
        view: discord.ui.View = kwargs["view"]

        self.assertIsInstance(embed, discord.Embed)
        self.assertEqual(embed.color.value if embed.color else None, 0xF1C40F)
        self.assertEqual(embed.url, "https://siloneedsleep.xyz")
        self.assertEqual(embed.author.name, "👑 NHÀ PHÁT TRIỂN & SÁNG LẬP MOONYS BOT")
        self.assertEqual(embed.author.url, "https://siloneedsleep.xyz")
        self.assertEqual(embed.title, "✨ Giới Thiệu Owner: Silo")
        self.assertEqual(embed.thumbnail.url, fake_owner.display_avatar.url)
        self.assertEqual(embed.image.url, fake_owner.banner.url)
        self.assertIn("siloneedsleep.xyz", embed.description or "")
        self.assertIn("discord.gg/moonys", embed.description or "")
        self.assertIsNotNone(embed.timestamp)
        self.assertIn("siloneedsleep.xyz", embed.footer.text or "")
        self.assertIn(requester.display_name, embed.footer.text or "")

        fields_by_name = {f.name: f.value for f in embed.fields}
        self.assertIn("👤 Tài khoản Discord", fields_by_name)
        self.assertIn(f"<@{DEFAULT_BOT_OWNER_ID}>", fields_by_name["👤 Tài khoản Discord"] or "")
        self.assertIn("`siloneedsleep`", fields_by_name["👤 Tài khoản Discord"] or "")
        self.assertEqual(fields_by_name["🆔 Owner ID"], f"`{DEFAULT_BOT_OWNER_ID}`")
        self.assertEqual(fields_by_name["📡 Trạng thái"], "🟢 Đang trực tuyến")
        self.assertIn("📅 Tham gia Discord", fields_by_name)
        eco_val = fields_by_name["🌐 Website & Hệ sinh thái"] or ""
        self.assertIn("https://siloneedsleep.xyz", eco_val)
        self.assertIn("https://moonys.siloneedsleep.xyz", eco_val)
        self.assertIn("https://discord.gg/moonys", eco_val)
        self.assertIn("siloneedsleep.xyz", fields_by_name["💬 Liên hệ & Hỗ trợ"] or "")

        buttons = [item for item in view.children if isinstance(item, discord.ui.Button)]
        self.assertEqual(len(buttons), 2)
        self.assertEqual(buttons[0].label, "🌐 siloneedsleep.xyz")
        self.assertEqual(buttons[0].url, "https://siloneedsleep.xyz")
        self.assertEqual(buttons[1].label, "💬 Cộng đồng Moonys")
        self.assertEqual(buttons[1].url, "https://discord.gg/moonys")

    async def test_ownerinfo_banner_fallback_app_owner_resolution_and_locales(self) -> None:
        util_cog = self.bot.get_cog("Utility")
        assert util_cog is not None
        requester = self.guild.get_member(41)
        assert requester is not None

        # Fallback to application.owner when settings.owner_id is None
        self.bot.settings = Settings(
            "offline", "m!", "", "test", Path(":memory:"), None, owner_id=None
        )
        fake_app_owner = self._make_fake_owner(owner_id=888777, banner_url=None)
        await self.bot.db.configure(self.guild.id, language="en")

        with (
            patch.object(
                Moonys,
                "application",
                property(lambda _: SimpleNamespace(owner=SimpleNamespace(id=888777))),
            ),
            patch.object(self.bot, "fetch_user", AsyncMock(return_value=fake_app_owner)),
        ):
            ctx = self._make_ctx(requester)
            await util_cog.ownerinfo.callback(util_cog, ctx)

        embed: discord.Embed = ctx.send.await_args.kwargs["embed"]
        self.assertEqual(embed.title, "✨ Meet the Owner: Silo")
        self.assertEqual(embed.url, "https://siloneedsleep.xyz")
        # User had no banner, so guild.banner.url is used cleanly
        self.assertIsNotNone(embed.image.url)
        self.assertIn("guildbanner123", embed.image.url or "")

        # Strict vi.json & en.json key parity
        locales_dir = Path(__file__).resolve().parents[1] / "bot" / "locales"
        vi = json.loads((locales_dir / "vi.json").read_text(encoding="utf-8"))
        en = json.loads((locales_dir / "en.json").read_text(encoding="utf-8"))
        self.assertEqual(set(vi.keys()), set(en.keys()))
        self.assertIn("help.cmd.ownerinfo", vi)
        self.assertIn("help.cmd.ownerinfo", en)
