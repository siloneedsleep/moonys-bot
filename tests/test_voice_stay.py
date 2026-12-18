from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.config import Settings
from bot.database.models import (
    DEFAULT_VOICE_STAY_CHANNEL_ID,
    DEFAULT_VOICE_STAY_GUILD_ID,
)
from bot.main import Moonys
from bot.ui.v2_factory import extract_v2_text
from bot.utils.discord_io import RankDenied


class VoiceStayPinned247Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test",
                Path(":memory:"),
                None,
                owner_id=914831312295165982,
            )
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(return_value=False)
        cog = self.bot.get_cog("VoiceStay")
        assert cog is not None
        self.cog: Any = cog

    def _build_guild_and_channels(
        self, guild_id: int = DEFAULT_VOICE_STAY_GUILD_ID
    ) -> tuple[MagicMock, MagicMock, MagicMock, MagicMock]:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        guild.owner_id = 10001
        guild.voice_client = None
        guild.change_voice_state = AsyncMock()

        allow_perms = discord.Permissions(view_channel=True, connect=True)

        pinned_ch = MagicMock(spec=discord.VoiceChannel)
        pinned_ch.id = DEFAULT_VOICE_STAY_CHANNEL_ID
        pinned_ch.mention = f"<#{DEFAULT_VOICE_STAY_CHANNEL_ID}>"
        pinned_ch.permissions_for = MagicMock(return_value=allow_perms)
        pinned_ch.connect = AsyncMock()

        other_ch = MagicMock(spec=discord.VoiceChannel)
        other_ch.id = 999888777666555
        other_ch.mention = "<#999888777666555>"
        other_ch.permissions_for = MagicMock(return_value=allow_perms)
        other_ch.connect = AsyncMock()

        channels = {pinned_ch.id: pinned_ch, other_ch.id: other_ch}
        guild.get_channel = MagicMock(side_effect=lambda cid: channels.get(cid))

        bot_member = MagicMock(spec=discord.Member)
        bot_member.id = 555555
        bot_member.guild = guild
        bot_member.voice = None
        guild.me = bot_member

        return guild, pinned_ch, other_ch, bot_member

    def _make_ctx(
        self, guild: MagicMock, author: MagicMock
    ) -> commands.Context[Any]:
        ctx = MagicMock(spec=commands.Context)
        ctx.guild = guild
        ctx.author = author
        ctx.interaction = None
        ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
        return ctx

    async def test_default_pinned_channel_for_primary_moonys_guild(self) -> None:
        cfg = await self.bot.db.config(DEFAULT_VOICE_STAY_GUILD_ID)
        self.assertTrue(cfg.voice_stay_enabled)
        self.assertEqual(cfg.voice_stay_channel_id, DEFAULT_VOICE_STAY_CHANNEL_ID)
        self.assertTrue(cfg.voice_stay_mute)
        self.assertTrue(cfg.voice_stay_deaf)

    async def test_auto_reconnect_on_disconnect_and_drag_to_other_channel(self) -> None:
        guild, pinned_ch, other_ch, bot_member = self._build_guild_and_channels()
        fake_vc = MagicMock(spec=discord.VoiceClient)
        fake_vc.is_connected.return_value = True
        fake_vc.is_playing.return_value = False
        fake_vc.is_paused.return_value = False
        fake_vc.channel = other_ch
        fake_vc.move_to = AsyncMock()
        fake_vc.disconnect = AsyncMock()
        pinned_ch.connect = AsyncMock(return_value=fake_vc)

        bot_user = SimpleNamespace(id=bot_member.id)
        with (
            patch.object(
                type(self.bot),
                "user",
                new_callable=lambda: property(lambda _: bot_user),
            ),
            patch("bot.cogs.voice_stay.asyncio.sleep", AsyncMock()),
        ):
            before_vs = MagicMock(spec=discord.VoiceState)
            before_vs.channel = pinned_ch
            after_disconnected = MagicMock(spec=discord.VoiceState)
            after_disconnected.channel = None

            await self.cog.on_voice_state_update(
                bot_member, before_vs, after_disconnected
            )
            pinned_ch.connect.assert_awaited_once_with(
                self_mute=True, self_deaf=True, reconnect=True
            )

            guild.voice_client = fake_vc
            after_dragged = MagicMock(spec=discord.VoiceState)
            after_dragged.channel = other_ch
            after_dragged.self_mute = True
            after_dragged.self_deaf = True

            await self.cog.on_voice_state_update(bot_member, before_vs, after_dragged)
            fake_vc.move_to.assert_awaited_once_with(pinned_ch)
            guild.change_voice_state.assert_awaited_with(
                channel=pinned_ch, self_mute=True, self_deaf=True
            )

    async def test_yields_to_voice_ai_music_radio_and_stops_after_roiroom(self) -> None:
        guild, pinned_ch, other_ch, _ = self._build_guild_and_channels()
        fake_vc = MagicMock(spec=discord.VoiceClient)
        fake_vc.is_connected.return_value = True
        fake_vc.is_playing.return_value = False
        fake_vc.is_paused.return_value = False
        fake_vc.channel = other_ch
        fake_vc.disconnect = AsyncMock()
        guild.voice_client = fake_vc

        fake_music = MagicMock()
        fake_music.is_managing_voice = MagicMock(return_value=True)
        fake_music.has_active_session = MagicMock(return_value=True)

        with (
            patch.object(
                self.bot,
                "get_cog",
                side_effect=lambda name: fake_music if name == "Music" else None,
            ),
            patch.object(
                type(self.bot),
                "guilds",
                new_callable=lambda: property(lambda _: [guild]),
            ),
        ):
            self.assertTrue(self.cog._is_voice_occupied_by_other_feature(guild))
            reconnected = await self.cog.check_all_guilds()
            self.assertEqual(reconnected, 0)
            pinned_ch.connect.assert_not_awaited()

        owner = MagicMock(spec=discord.Member)
        owner.id = guild.owner_id
        owner.guild = guild
        owner.guild_permissions = discord.Permissions(administrator=True)

        roi_ctx = self._make_ctx(guild, owner)
        await self.cog.roiroom.callback(self.cog, roi_ctx)
        fake_vc.disconnect.assert_awaited_once_with(force=True)

        sent_kwargs = roi_ctx.send.await_args.kwargs
        self.assertIn("view", sent_kwargs)
        self.assertNotIn("embed", sent_kwargs)
        self.assertIsInstance(sent_kwargs["view"], discord.ui.LayoutView)

        cfg_after = await self.bot.db.config(guild.id)
        self.assertFalse(cfg_after.voice_stay_enabled)
        self.assertIsNone(cfg_after.voice_stay_channel_id)

        guild.voice_client = None
        with patch.object(
            type(self.bot),
            "guilds",
            new_callable=lambda: property(lambda _: [guild]),
        ):
            self.assertEqual(await self.cog.check_all_guilds(), 0)
            pinned_ch.connect.assert_not_awaited()

    async def test_owner_guard_default_pinned_treoroom_and_v2_card(self) -> None:
        guild, pinned_ch, _, _ = self._build_guild_and_channels()
        fake_vc = MagicMock(spec=discord.VoiceClient)
        fake_vc.is_connected.return_value = True
        fake_vc.channel = pinned_ch
        pinned_ch.connect = AsyncMock(return_value=fake_vc)

        regular = MagicMock(spec=discord.Member)
        regular.id = 222222
        regular.guild = guild
        regular.guild_permissions = discord.Permissions.none()

        with self.assertRaises(RankDenied):
            await self.cog.treoroom.callback(
                self.cog, self._make_ctx(guild, regular), None
            )

        owner_bot = MagicMock(spec=discord.Member)
        owner_bot.id = 914831312295165982
        owner_bot.guild = guild
        owner_bot.voice = None
        owner_bot.guild_permissions = discord.Permissions.none()

        ctx = self._make_ctx(guild, owner_bot)
        await self.cog.treoroom.callback(self.cog, ctx, None, mute=True, deaf=True)

        pinned_ch.connect.assert_awaited_once_with(
            self_mute=True, self_deaf=True, reconnect=True
        )
        sent_kwargs = ctx.send.await_args.kwargs
        self.assertIn("view", sent_kwargs)
        self.assertNotIn("embed", sent_kwargs)
        self.assertNotIn("content", sent_kwargs)
        view = sent_kwargs["view"]
        self.assertIsInstance(view, discord.ui.LayoutView)
        rendered = extract_v2_text(view)
        self.assertIn(f"<#{DEFAULT_VOICE_STAY_CHANNEL_ID}>", rendered)


if __name__ == "__main__":
    unittest.main()
