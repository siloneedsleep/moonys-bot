from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.autoresponder import AutoResponder, render_autoresponder_text
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.models import AutoResponderRule
from bot.main import Moonys
from bot.utils.mention_helper import extract_discord_mentions, resolve_guild_mentions


class AutoResponderPingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "autores_ping.db"
        self.settings = Settings(
            "offline",
            "m!",
            "",
            "test",
            self.db_path,
            None,
            owner_id=914831312295165982,
        )
        self.bot = Moonys(self.settings)
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()

        # Verify global bot AllowedMentions never strips user or role pings
        self.assertIs(self.bot.allowed_mentions.users, True)
        self.assertIs(self.bot.allowed_mentions.roles, True)
        self.assertFalse(self.bot.allowed_mentions.everyone)

        self.guild = MagicMock(spec=discord.Guild, id=ALLOWED_GUILD_ID)
        self.guild.name = "Moonys Ping HQ"
        self.guild.member_count = 100
        self.guild.emojis = []

        self.author = MagicMock(spec=discord.Member, id=111111111111111111, bot=False)
        self.author.name = "alice_vn"
        self.author.global_name = "Alice Nguyen"
        self.author.display_name = "Alice"

        self.staff_user = MagicMock(
            spec=discord.Member, id=222222222222222222, bot=False
        )
        self.staff_user.name = "mod_silo"
        self.staff_user.global_name = "Silo Mod"
        self.staff_user.display_name = "SiloStaff"

        self.everyone_role = MagicMock(spec=discord.Role, id=ALLOWED_GUILD_ID)
        self.everyone_role.name = "@everyone"
        self.everyone_role.is_default.return_value = True

        self.support_role = MagicMock(spec=discord.Role, id=333333333333333333)
        self.support_role.name = "Support Team"
        self.support_role.is_default.return_value = False

        self.guild.members = [self.author, self.staff_user]
        self.guild.roles = [self.everyone_role, self.support_role]

        self.channel = MagicMock(
            spec=discord.TextChannel, id=501, guild=self.guild
        )
        self.channel.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=880001)
        )
        self.cog = self.bot.cog(AutoResponder)

    def _message(self, content: str) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.guild = self.guild
        msg.channel = self.channel
        msg.author = self.author
        msg.content = content
        msg.reply = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=880002)
        )
        msg.delete = AsyncMock()
        return msg

    def test_mention_resolver_and_extractor(self) -> None:
        resolved = resolve_guild_mentions(
            self.guild,
            "Nhờ @mod_silo và @Support Team hỗ trợ (không ping @everyone hay mail test@mod_silo.com)!",
        )
        self.assertIn(f"<@{self.staff_user.id}>", resolved)
        self.assertIn(f"<@&{self.support_role.id}>", resolved)
        self.assertIn("test@mod_silo.com", resolved)
        self.assertIn("@everyone", resolved)

        tags = extract_discord_mentions(
            f"Chào <@{self.author.id}> <@!{self.author.id}> và <@{self.staff_user.id}> cùng <@&{self.support_role.id}>!"
        )
        self.assertEqual(
            tags,
            [
                f"<@{self.author.id}>",
                f"<@{self.staff_user.id}>",
                f"<@&{self.support_role.id}>",
            ],
        )

    async def test_plain_text_autoresponder_pings_users_and_roles(self) -> None:
        await self.cog.save_rule(
            AutoResponderRule(
                rule_id="txtping",
                guild_id=self.guild.id,
                trigger="cần hỗ trợ",
                match_mode="contains",
                response_text="Chào {user}, đã gọi @SiloStaff và @Support Team tới giúp bạn!",
                use_embed=False,
                reply_to_message=True,
                cooldown_seconds=0,
            )
        )
        msg = self._message("Mình cần hỗ trợ gấp ạ")
        rendered = render_autoresponder_text(
            "Chào {user}, đã gọi @SiloStaff và @Support Team!",
            msg,
            bot=self.bot,
        )
        self.assertIn(f"<@{self.author.id}>", rendered)
        self.assertIn(f"<@{self.staff_user.id}>", rendered)
        self.assertIn(f"<@&{self.support_role.id}>", rendered)

        await self.cog.on_message(msg)
        msg.reply.assert_awaited_once()
        kw = msg.reply.await_args.kwargs
        self.assertIn(f"<@{self.author.id}>", kw["content"])
        self.assertIn(f"<@{self.staff_user.id}>", kw["content"])
        self.assertIn(f"<@&{self.support_role.id}>", kw["content"])
        allowed: discord.AllowedMentions = kw["allowed_mentions"]
        self.assertIs(allowed.users, True)
        self.assertIs(allowed.roles, True)
        self.assertFalse(allowed.everyone)
        self.assertTrue(allowed.replied_user)

    async def test_embed_autoresponder_extracts_user_and_role_mentions_into_content(
        self,
    ) -> None:
        await self.cog.save_rule(
            AutoResponderRule(
                rule_id="embping",
                guild_id=self.guild.id,
                trigger="ticket vip",
                match_mode="contains",
                response_text="Xin chào {user}! Đã báo cho @mod_silo và <@&333333333333333333>.",
                use_embed=True,
                embed_title="Hỗ Trợ VIP",
                reply_to_message=False,
                cooldown_seconds=0,
            )
        )
        self.channel.send.reset_mock()
        msg = self._message("mở ticket vip giúp em")
        await self.cog.on_message(msg)
        self.channel.send.assert_awaited_once()
        kw = self.channel.send.await_args.kwargs
        self.assertEqual(
            kw["content"],
            f"<@{self.author.id}> <@{self.staff_user.id}> <@&{self.support_role.id}>",
        )
        self.assertIn(f"<@{self.staff_user.id}>", kw["embed"].description)
        self.assertIn(f"<@&{self.support_role.id}>", kw["embed"].description)
        allowed: discord.AllowedMentions = kw["allowed_mentions"]
        self.assertIs(allowed.users, True)
        self.assertIs(allowed.roles, True)
        self.assertFalse(allowed.everyone)
        self.assertFalse(allowed.replied_user)

        # Embed rule WITHOUT any mentions leaves content=None
        await self.cog.save_rule(
            AutoResponderRule(
                rule_id="embnoping",
                guild_id=self.guild.id,
                trigger="luật server",
                match_mode="exact",
                response_text="Hãy đọc kỹ kênh nội quy nhé!",
                use_embed=True,
                embed_title="Nội Quy",
                reply_to_message=False,
                cooldown_seconds=0,
            )
        )
        self.channel.send.reset_mock()
        msg_no_ping = self._message("luật server")
        await self.cog.on_message(msg_no_ping)
        self.channel.send.assert_awaited_once()
        self.assertIsNone(self.channel.send.await_args.kwargs["content"])


if __name__ == "__main__":
    unittest.main()
