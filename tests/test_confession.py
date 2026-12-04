from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.config import Settings
from bot.database.adapter import open_repository
from bot.database.models import ConfessionConfig, ConfessionEntry, ConfessionReply
from bot.main import Moonys
from bot.ui.confession_v2 import ConfessionButton, panel_view, public_view, review_view
from bot.utils.confession_helpers import (
    compute_author_hash,
    sanitize_confession_text,
    valid_image_url,
    validate_confession_submission,
)


class ConfessionHelpersTests(unittest.TestCase):
    def test_hash_and_sanitization(self):
        self.assertEqual(compute_author_hash(1, 2), compute_author_hash(1, 2))
        self.assertNotEqual(compute_author_hash(1, 2), compute_author_hash(2, 2))
        result = sanitize_confession_text("@everyone @here <@123456> <@&987654>\n\n\n\nXin chào")
        for raw in ("@everyone", "@here", "<@123456>", "<@&987654>"):
            self.assertNotIn(raw, result)
        self.assertNotIn("\n\n\n", result)
        self.assertLessEqual(len(sanitize_confession_text("a" * 3000)), 2000)

    def test_filters_and_images(self):
        now = datetime(2026, 1, 20, tzinfo=UTC)
        member = SimpleNamespace(id=2, bot=False, created_at=now - timedelta(days=10))
        cfg = ConfessionConfig(1, min_account_days=3, blocked_words=["banned"])
        valid = lambda text, image=None: validate_confession_submission(text, image, cfg, member, now=now)[0]
        self.assertTrue(valid("Một tâm sự bình thường"))
        self.assertFalse(valid("Mời vào discord.gg/abc nhé"))
        self.assertFalse(valid("Chứa từ BANNED ở đây"))
        self.assertFalse(valid("Một tâm sự bình thường", "javascript:alert(1)"))
        self.assertTrue(valid("Một tâm sự bình thường", "https://example.com/image.png?x=1"))
        self.assertFalse(valid_image_url("https://cdn.discordapp.com.evil.test/x"))
        member.created_at = now - timedelta(days=1)
        self.assertFalse(valid("Một tâm sự bình thường"))
        member.created_at = now - timedelta(days=10)
        cfg.banned_user_ids = [2]
        self.assertFalse(valid("Một tâm sự bình thường"))


class ConfessionPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_crud_counters_and_stats(self):
        with TemporaryDirectory() as directory:
            settings = Settings("offline", "m!", "", "test", Path(directory) / "cfs.sqlite3", None)
            repo = await open_repository(settings)
            try:
                cfg = await repo.get_confession_config(1)
                cfg.public_channel_id, cfg.banned_user_ids = 21, [99]
                await repo.upsert_confession_config(cfg)
                counters = await asyncio.gather(*(repo.increment_confession_counter(1) for _ in range(12)))
                self.assertEqual(sorted(counters), list(range(1, 13)))
                await repo.upsert_confession_config(cfg)
                self.assertEqual((await repo.get_confession_config(1)).counter, 12)
                entry = ConfessionEntry(1, 123, author_id=42, content="private identity", number=1, status="approved", reply_count=1)
                reply = ConfessionReply(1, 456, confession_id=entry.confession_id, author_id=42, is_op=True, reply_number=1, content="hello")
                await repo.create_confession_entry(entry)
                await repo.create_confession_reply(reply)
                self.assertEqual((await repo.get_confession_by_number(1, 1)).author_id, 42)
                self.assertTrue((await repo.list_confession_replies(1, entry.confession_id))[0].is_op)
                self.assertEqual((await repo.get_confession_stats(1))["banned"], 1)
            finally:
                await repo.close()
            repo = await open_repository(settings)
            try:
                self.assertEqual((await repo.get_confession_by_id(1, entry.confession_id)).status, "approved")
                self.assertIsNone(await repo.get_confession_by_id(2, entry.confession_id))
            finally:
                await repo.close()

    async def test_layout_privacy_and_aliases(self):
        guild = MagicMock(spec=discord.Guild, id=100)
        guild.icon, guild.emojis = None, []
        cfg = ConfessionConfig(100)
        entry = ConfessionEntry(100, 123, author_id=987654321012345678, author_hash="#1234", content="Chào mọi người @everyone <@987654321012345678>", image_url="https://example.com/987654321012345678.png", number=3, status="approved")
        bot = MagicMock()
        bot.emojis = []
        public = public_view(entry, cfg, guild, bot)
        payload = str(public.to_components())
        self.assertIsInstance(public, discord.ui.LayoutView)
        self.assertNotIn(str(entry.author_id), payload)
        self.assertNotIn(entry.author_hash, payload)
        self.assertNotIn("@everyone", payload)
        self.assertIsNone(panel_view(cfg, guild).timeout)
        self.assertIn(entry.author_hash, str(review_view(entry).to_components()))
        self.assertNotIn(str(entry.author_id), str(review_view(entry).to_components()))
        self.assertTrue(ConfessionButton.__discord_ui_compiled_template__.fullmatch("cfs_approve:000000007b"))
        client = Moonys(Settings("offline", "m!", "", "test", Path(":memory:"), None))
        await client.__aenter__()
        self.addAsyncCleanup(client.__aexit__, None, None, None)
        with patch.object(client.tree, "sync", AsyncMock(return_value=[])):
            await client.setup_hook()
        self.assertEqual(client.get_command("cf").name, "coinflip")
        self.assertIs(client.get_command("cfs"), client.get_command("confess"))
        self.assertIsNotNone(client.tree.get_command("confess").get_command("setup"))
        self.assertLessEqual(len(client.tree.get_commands()), 100)

class ConfessionFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Moonys(Settings("offline", "m!", "", "test", Path(":memory:"), None))
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(return_value=False)
        self.cog = self.bot.get_cog("Confession")
        self.guild = MagicMock(spec=discord.Guild, id=100, owner_id=555)
        self.guild.icon, self.guild.emojis = None, []
        self.channel = MagicMock(spec=discord.TextChannel, id=200)
        self.channel.guild = self.guild
        self.message = MagicMock(spec=discord.Message, id=900)
        self.message.edit = AsyncMock()
        self.channel.send = AsyncMock(return_value=self.message)
        self.channel.fetch_message = AsyncMock(return_value=self.message)
        self.guild.get_channel.side_effect = lambda uid: self.channel if uid == 200 else None
        self.guild.get_member.return_value = None
        self.cfg = ConfessionConfig(100, public_channel_id=200, min_account_days=0)
        await self.bot.db.upsert_confession_config(self.cfg)

    async def test_approval_is_atomic_and_public_has_no_identity(self):
        entry = ConfessionEntry(100, 123, author_id=987654321012345678, content="Đây là tâm sự đủ dài", author_hash="#ABCD")
        await self.bot.db.create_confession_entry(entry)
        results = await asyncio.gather(self.cog.publish_entry(self.guild, entry, 15), self.cog.publish_entry(self.guild, entry, 15), return_exceptions=True)
        self.assertEqual(sum(isinstance(value, ValueError) for value in results), 1)
        self.assertEqual(self.channel.send.await_count, 1)
        payload = str(self.channel.send.await_args.kwargs["view"].to_components())
        self.assertNotIn(str(entry.author_id), payload)
        self.assertNotIn(entry.author_hash, payload)
        self.assertEqual(self.channel.send.await_args.kwargs["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())
        saved = await self.bot.db.get_confession_by_id(100, entry.confession_id)
        self.assertEqual((saved.status, saved.number, saved.public_message_id), ("approved", 1, 900))
        self.assertEqual((await self.bot.db.get_confession_config(100)).counter, 1)

    async def test_reject_and_ban_recheck_permissions(self):
        self.cfg.review_channel_id = 201
        await self.bot.db.upsert_confession_config(self.cfg)
        entry = ConfessionEntry(100, 123, author_id=6789, content="Một nội dung cần duyệt", review_channel_id=201, review_message_id=333)
        await self.bot.db.create_confession_entry(entry)
        member = MagicMock(spec=discord.Member, id=15, bot=False)
        member.guild, member.roles = self.guild, []
        member.guild_permissions = discord.Permissions(manage_messages=True)
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild, interaction.user, interaction.channel_id = self.guild, member, 201
        interaction.message = MagicMock(spec=discord.Message, id=333)
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        self.cog.update_review = AsyncMock()
        self.cog.private_queue = AsyncMock(return_value=self.channel)
        await self.cog.moderate(interaction, entry.confession_id, "ban")
        saved = await self.bot.db.get_confession_by_id(100, entry.confession_id)
        self.assertEqual(saved.status, "rejected")
        self.assertIn(6789, (await self.bot.db.get_confession_config(100)).banned_user_ids)
        rendered = str(interaction.edit_original_response.await_args.kwargs["view"].to_components())
        self.assertNotIn("6789", rendered)

    async def test_op_reply_does_not_expose_author(self):
        entry = ConfessionEntry(100, 123, author_id=5678, content="Một confession đủ dài", number=1, status="approved", public_channel_id=200, public_message_id=900)
        await self.bot.db.create_confession_entry(entry)
        thread = MagicMock(spec=discord.Thread, id=700)
        thread.send = AsyncMock(return_value=MagicMock(spec=discord.Message, id=701))
        self.message.thread = None
        self.message.fetch_thread = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404, reason="Not Found"), "missing"))
        self.message.create_thread = AsyncMock(return_value=thread)
        author = MagicMock(spec=discord.Member, id=5678, bot=False)
        author.created_at = datetime.now(UTC) - timedelta(days=30)
        await self.cog.submit_reply(self.guild, author, self.cfg, entry.confession_id, "Tôi là tác giả")
        reply = (await self.bot.db.list_confession_replies(100, entry.confession_id))[0]
        self.assertTrue(reply.is_op)
        payload = str(thread.send.await_args.kwargs["view"].to_components())
        self.assertIn("(OP)", payload)
        self.assertNotIn("5678", payload)

    def test_review_channel_must_not_be_public(self):
        from bot.cogs.confession import private_review_channel

        self.channel.overwrites = {}
        self.channel.permissions_for.return_value = discord.Permissions(view_channel=True)
        self.assertFalse(private_review_channel(self.guild, self.channel, self.cfg))
        self.channel.permissions_for.return_value = discord.Permissions.none()
        self.assertTrue(private_review_channel(self.guild, self.channel, self.cfg))

    async def test_failed_publication_restores_pending(self):
        entry = ConfessionEntry(100, 124, author_id=1234, content="Nội dung đủ dài để kiểm tra")
        await self.bot.db.create_confession_entry(entry)
        response = MagicMock(status=403, reason="Forbidden")
        self.channel.send.side_effect = discord.Forbidden(response, "no permission")
        with self.assertRaises(discord.Forbidden):
            await self.cog.publish_entry(self.guild, entry, 15)
        saved = await self.bot.db.get_confession_by_id(100, entry.confession_id)
        self.assertEqual((saved.status, saved.publishing, saved.number), ("pending", False, None))
        self.assertEqual((await self.bot.db.get_confession_config(100)).counter, 0)

    def test_shared_bot_role_cannot_grant_review_access(self):
        from bot.cogs.confession import private_review_channel

        role = MagicMock(spec=discord.Role, id=80)
        self.guild.me = MagicMock(spec=discord.Member, id=500, roles=[role])
        self.channel.permissions_for.return_value = discord.Permissions.none()
        self.channel.overwrites = {role: discord.PermissionOverwrite(view_channel=True)}
        self.assertFalse(private_review_channel(self.guild, self.channel, self.cfg))

    def test_inherited_nonstaff_role_cannot_view_queue(self):
        from bot.cogs.confession import private_review_channel

        role = MagicMock(spec=discord.Role, id=81)
        role.permissions = discord.Permissions.none()
        self.guild.roles = [role]
        self.channel.overwrites = {}
        self.channel.permissions_for.side_effect = lambda subject: discord.Permissions(view_channel=subject is role)
        self.assertFalse(private_review_channel(self.guild, self.channel, self.cfg))

    async def test_recover_publication_after_ambiguous_send(self):
        entry = ConfessionEntry(100, 125, author_id=5678, author_hash="#ABCD", content="Một confession đủ dài", number=1, publishing=True, public_channel_id=200)
        await self.bot.db.create_confession_entry(entry)
        self.bot._connection.user = SimpleNamespace(id=500)
        self.message.author = SimpleNamespace(id=500)
        components = public_view(entry, self.cfg, self.guild, self.bot).to_components()
        self.message.components = [SimpleNamespace(to_dict=lambda data=data: data) for data in components]
        async def history(**kwargs):
            yield self.message
        self.channel.history = history
        self.cog.update_review = AsyncMock()
        recovered = await self.cog.recover_publication(self.guild, entry)
        self.assertEqual((recovered.status, recovered.publishing, recovered.public_message_id), ("approved", False, 900))
        self.assertEqual((await self.bot.db.get_confession_by_id(100, entry.confession_id)).status, "approved")
