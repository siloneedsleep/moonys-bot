from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.config import Settings
from bot.main import Moonys
from bot.services.gemini_service import GeminiError
from bot.services.status_update import parse_announcement
from bot.ui.status_update_v2 import StatusPreview
from bot.ui.v2_factory import extract_v2_text


class StatusUpdateCogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test",
                Path(":memory:"),
                None,
                owner_id=1234,
                gemini_api_key="test-key",
            )
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(return_value=False)

        self.guild = MagicMock(spec=discord.Guild, id=100, owner_id=909)
        self.guild.name = "Moonys Server"
        self.guild.icon = None
        self.guild.me = MagicMock(spec=discord.Member, id=500, bot=True)

        self.notify_role = MagicMock(spec=discord.Role, id=300, managed=False)
        self.notify_role.name = "Thông báo Cập nhật"
        self.notify_role.mention = "<@&300>"
        self.notify_role.is_default.return_value = False
        self.guild.roles = [self.notify_role]
        self.guild.get_role.side_effect = lambda rid: (
            self.notify_role if rid == 300 else None
        )

        self.channel = MagicMock(spec=discord.TextChannel, id=201)
        self.channel.guild = self.guild
        self.channel.mention = "<#201>"
        self.channel.send = AsyncMock(
            return_value=MagicMock(
                spec=discord.Message,
                id=9001,
                jump_url="https://discord.com/channels/100/201/9001",
            )
        )
        self.guild.get_channel.side_effect = lambda cid: (
            self.channel if cid == 201 else None
        )

    def _member(self, uid: int, *, admin: bool = False) -> MagicMock:
        member = MagicMock(spec=discord.Member, id=uid, bot=False, mention=f"<@{uid}>")
        member.display_name = f"User{uid}"
        member.guild = self.guild
        member.guild_permissions = (
            discord.Permissions(administrator=True)
            if admin
            else discord.Permissions.none()
        )
        return member

    def _ctx(self, author: discord.Member) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.channel
        ctx.author = author
        ctx.command = None
        ctx.interaction = None
        msg = MagicMock(spec=discord.Message, id=7001)
        msg.edit = AsyncMock()
        ctx.send = AsyncMock(return_value=msg)
        return ctx

    async def test_model_name_owner_parity_and_publish_flow(self) -> None:
        self.assertEqual(self.bot.settings.gemini_status_model, "gemini-3.1-pro-preview")
        cog = self.bot.get_cog("StatusUpdate")
        self.assertIsNotNone(cog)
        cmd = self.bot.get_command("upstatus")
        self.assertIn("updatestatus", cmd.aliases)
        self.assertIn("botstatus", cmd.aliases)

        # Regular & non-owner Admin denied with V2 status.denied card
        admin_member = self._member(88, admin=True)
        err_ctx = self._ctx(admin_member)
        with self.assertRaises(commands.CheckFailure) as exc_info:
            await cmd.can_run(err_ctx)
        await cog.upstatus_error(err_ctx, exc_info.exception)
        self.assertIsInstance(
            err_ctx.send.await_args.kwargs["view"], discord.ui.LayoutView
        )

        draft = parse_announcement(
            json.dumps(
                {
                    "title": "🚀 Cập nhật Moonys v2.0",
                    "body": "Nhiều tính năng mới!\n{{NOTIFY_ROLE}}\n• Hỗ trợ Ticket & Parity.",
                }
            )
        )

        # Both Server Owner (909) & Bot Owner (1234) can generate & preview
        for owner in (self._member(909), self._member(1234)):
            ctx = self._ctx(owner)
            with patch(
                "bot.cogs.status_update.generate_status",
                AsyncMock(return_value=draft),
            ) as gen_mock:
                await cmd.callback(cog, ctx, notes="Cập nhật mới")
                self.assertEqual(gen_mock.await_args.args[1], "gemini-3.1-pro-preview")
            preview = ctx.send.return_value.edit.await_args.kwargs["view"]
            self.assertIsInstance(preview, StatusPreview)
            self.assertEqual(preview.role_id, 300)
            self.assertIn("<@&300>", extract_v2_text(preview))

        # Publish via button sends Components V2 card with single-role AllowedMentions
        owner = self._member(909)
        ctx = self._ctx(owner)
        with patch(
            "bot.cogs.status_update.generate_status", AsyncMock(return_value=draft)
        ):
            await cmd.callback(cog, ctx, notes="Ghi chú phát hành")
        preview: StatusPreview = ctx.send.return_value.edit.await_args.kwargs["view"]
        preview.channel_id = 201

        pub_inter = MagicMock(spec=discord.Interaction)
        pub_inter.user = owner
        pub_inter.guild = self.guild
        pub_inter.response.defer = AsyncMock()
        pub_inter.edit_original_response = AsyncMock()

        await preview.finish(pub_inter, True)
        self.channel.send.assert_awaited_once()
        kwargs = self.channel.send.await_args.kwargs
        self.assertIsInstance(kwargs["view"], discord.ui.LayoutView)
        am = kwargs["allowed_mentions"]
        self.assertEqual(
            am.to_dict(),
            discord.AllowedMentions(everyone=False, users=False, roles=[self.notify_role], replied_user=False).to_dict(),
        )
        self.assertTrue(preview.done)

    async def test_gemini_error_renders_danger_v2_card(self) -> None:
        cog = self.bot.get_cog("StatusUpdate")
        ctx = self._ctx(self._member(909))
        with patch(
            "bot.cogs.status_update.generate_status",
            AsyncMock(side_effect=GeminiError("ask.quota")),
        ):
            await cog.upstatus.callback(cog, ctx, notes="Cập nhật")
        err_view = ctx.send.return_value.edit.await_args.kwargs["view"]
        self.assertIsInstance(err_view, discord.ui.LayoutView)
        self.assertIn("hết hạn mức", extract_v2_text(err_view))
