from __future__ import annotations

import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands
from PIL import Image

from bot.cogs.leveling import Leveling
from bot.config import ALLOWED_GUILD_ID
from bot.database.adapter import record_body
from bot.database.models import LevelingConfig, UserLevelData
from bot.services.leveling import (
    eligible_voice_members,
    gain_xp,
    level_for_xp,
    multiplier,
    safe_reward_role,
    total_for_level,
    xp_needed_for_level,
)
from bot.utils.rank_card import render_rank_card


class LevelingMathTests(unittest.TestCase):
    def test_curve_boundaries(self) -> None:
        for level in range(100):
            total = total_for_level(level)
            self.assertEqual(level_for_xp(total), level)
            self.assertEqual(total_for_level(level + 1) - total, xp_needed_for_level(level))
            self.assertEqual(level_for_xp(total_for_level(level + 1) - 1), level)
        user = UserLevelData(1, 2)
        self.assertEqual(gain_xp(user, 100), (0, 1))
        self.assertEqual(gain_xp(user, -100), (1, 1))

    def test_config_mongo_and_json_keys(self) -> None:
        cfg = LevelingConfig(1, role_rewards={3: 42}, xp_multiplier_roles={42: 1.5})
        body = record_body(cfg)
        self.assertEqual(body["role_rewards"], {"3": 42})
        restored = LevelingConfig(**json.loads(json.dumps(body)))
        self.assertEqual(restored.role_rewards, {3: 42})
        self.assertEqual(restored.xp_multiplier_roles, {42: 1.5})

    def test_multiplier_and_privileged_role(self) -> None:
        cfg = LevelingConfig(1, xp_multiplier_roles={2: 2.0, 3: 3.0})
        member = SimpleNamespace(roles=[SimpleNamespace(id=2), SimpleNamespace(id=3)])
        self.assertEqual(multiplier(cfg, member), 3.0)
        guild = MagicMock(id=1)
        role = MagicMock()
        role.guild.id = 1
        role.is_default.return_value = False
        role.managed = False
        role.tags = None
        role.__lt__.return_value = True
        role.permissions = SimpleNamespace(administrator=True)
        self.assertFalse(safe_reward_role(role, guild))
        role.permissions = SimpleNamespace(administrator=False)
        self.assertTrue(safe_reward_role(role, guild))
        role.__lt__.return_value = False
        self.assertFalse(safe_reward_role(role, guild))

    def test_rank_png(self) -> None:
        png = render_rank_card("Moonys", b"", 1, 2, 20, 100, 10, 30, "#C8B6FF")
        with Image.open(io.BytesIO(png)) as result:
            self.assertEqual(result.size, (934, 282))
            self.assertEqual(result.format, "PNG")

    def test_rank_card_uses_bundled_font_and_selected_language(self) -> None:
        from bot.utils.i18n import t
        from bot.utils.rank_card import RANK_FONT

        self.assertTrue(RANK_FONT.is_file())
        with patch("bot.utils.rank_card.t", wraps=t) as translate:
            png = render_rank_card("Nguyễn Ánh", b"", 1, 2, 20, 100, 10, 30, "#C8B6FF", lang="en")
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertTrue(all(call.args[0] == "en" for call in translate.call_args_list))

    def test_voice_requires_two_humans_but_only_awards_unmuted(self) -> None:
        def member(*, muted: bool = False, bot: bool = False):
            return SimpleNamespace(bot=bot, roles=[], voice=SimpleNamespace(
                self_mute=muted, self_deaf=False, mute=False, deaf=False))
        guild = SimpleNamespace(afk_channel=None)
        channel = SimpleNamespace(id=1, members=[member(), member(muted=True)])
        cfg = LevelingConfig(1)
        self.assertEqual(len(eligible_voice_members(channel, guild, cfg)), 1)
        channel.members.append(member())
        self.assertEqual(len(eligible_voice_members(channel, guild, cfg)), 2)
        guild.afk_channel = channel
        self.assertEqual(eligible_voice_members(channel, guild, cfg), [])

    def test_new_prefix_names(self) -> None:
        commands = {command.name: command for command in Leveling.__cog_commands__}
        self.assertEqual(
            set(commands),
            {"rank", "rankcard", "levels", "levelconfig", "leveladmin", "setexp"},
        )
        self.assertIn("ranktop", commands["levels"].aliases)

    def test_cooldowns_without_io(self) -> None:
        user = UserLevelData(1, 2)
        tx = SimpleNamespace(get=AsyncMock(return_value=user), put=AsyncMock())
        async def mutate(guild, users, operation):
            return await operation(tx)
        cog = Leveling(SimpleNamespace(db=SimpleNamespace(mutate=mutate)))
        member = SimpleNamespace(id=2, guild=SimpleNamespace(id=1), roles=[])
        cfg = LevelingConfig(1, announce_level_up=False)
        def complete(coroutine):
            with self.assertRaises(StopIteration) as result:
                coroutine.send(None)
            return result.exception.value
        self.assertEqual(complete(cog.award(member, cfg, 10, now=100)), (0, 0))
        self.assertIsNone(complete(cog.award(member, cfg, 10, now=101)))
        self.assertEqual(complete(cog.award(member, cfg, 10, voice=True, now=120)), (0, 0))
        self.assertIsNone(complete(cog.award(member, cfg, 10, voice=True, now=121)))
        self.assertEqual((user.total_messages, user.voice_minutes, user.xp), (2, 1, 20))


class LevelingCooldownTests(unittest.IsolatedAsyncioTestCase):
    async def test_rank_card_still_renders_when_avatar_cannot_be_downloaded(self) -> None:
        guild = MagicMock(spec=discord.Guild, id=1)
        member = MagicMock(spec=discord.Member, id=2, display_name="Nguyễn")
        member.display_avatar = SimpleNamespace(read=AsyncMock(side_effect=OSError("offline")))
        member.status = discord.Status.online
        db = SimpleNamespace(
            get=AsyncMock(return_value=UserLevelData(1, 2)),
            ranked=AsyncMock(return_value=[]),
            config=AsyncMock(return_value=SimpleNamespace(language="en")),
        )
        cog = Leveling(SimpleNamespace(db=db))
        ctx = MagicMock(spec=commands.Context)
        ctx.guild, ctx.author = guild, member
        ctx.send = AsyncMock()
        await cog.rank.callback(cog, ctx, member)
        files = ctx.send.await_args.kwargs["files"]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].filename, "rank.png")

    async def test_voice_tick_survives_database_error(self) -> None:
        guild = SimpleNamespace(id=ALLOWED_GUILD_ID)
        bot = SimpleNamespace(guilds=[guild], db=SimpleNamespace(get=AsyncMock(side_effect=RuntimeError("db"))))
        cog = Leveling(bot)
        with self.assertLogs("bot.cogs.leveling", level="ERROR"):
            await cog.voice_tick.coro(cog)

    async def test_message_cooldown_and_voice_deduplication(self) -> None:
        user = UserLevelData(1, 2)
        tx = SimpleNamespace(get=AsyncMock(return_value=user), put=AsyncMock())
        async def mutate(guild, users, operation):
            return await operation(tx)
        bot = SimpleNamespace(db=SimpleNamespace(mutate=mutate))
        cog = Leveling(bot)
        member = SimpleNamespace(id=2, guild=SimpleNamespace(id=1), roles=[])
        cfg = LevelingConfig(1, announce_level_up=False)
        self.assertEqual(await cog.award(member, cfg, 10, now=100), (0, 0))
        self.assertIsNone(await cog.award(member, cfg, 10, now=101))
        self.assertEqual(user.total_messages, 2)
        self.assertEqual(await cog.award(member, cfg, 10, voice=True, now=120), (0, 0))
        self.assertIsNone(await cog.award(member, cfg, 10, voice=True, now=121))
        self.assertEqual((user.xp, user.voice_minutes), (20, 1))
