from __future__ import annotations

import asyncio
import os
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView

from bot.config import Settings
from bot.database.adapter import MongoRepository, open_repository
from bot.database.models import NoteReminder, UserNotes
from bot.main import Moonys
from bot.services.notes import parse_note_time
from bot.utils.discord_io import Problem


class TimeTests(unittest.TestCase):
    def test_relative_and_vietnamese_clock(self):
        now = datetime(2026, 1, 1, 3, 0, tzinfo=UTC).timestamp()
        for raw, seconds in (
            ("30s", 30),
            ("15m", 900),
            ("2h", 7200),
            ("1d", 86400),
            ("1h30m", 5400),
            ("30d", 2592000),
        ):
            self.assertEqual(parse_note_time(raw, now), now + seconds)
        self.assertEqual(parse_note_time("11:30", now), now + 5400)
        self.assertEqual(parse_note_time("09:30", now), now + 84600)
        for raw in ("0s", "9s", "31d", "24:00", "12:60", "abc", "1hzzz", "9" * 200):
            with self.subTest(raw=raw), self.assertRaises(Problem):
                parse_note_time(raw, now)


class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_and_due_query(self):
        with TemporaryDirectory() as directory:
            settings = Settings("offline", "m!", os.getenv("MOONYS_TEST_MONGO_URI", ""),
                                f"moonys_note_test_{uuid4().hex}", Path(directory, "notes.sqlite3"), None)
            repo = await open_repository(settings)
            try:
                await repo.create_note(NoteReminder("a1b2c3d4", 41, 100, "Test", 1200, 1000))
                self.assertEqual(await repo.due_notes(1199), [])
                if not isinstance(repo, MongoRepository):
                    await repo.close()
                    repo = await open_repository(settings)
                self.assertEqual([note.note_id for note in await repo.due_notes(1200)], ["a1b2c3d4"])
                self.assertEqual([note.note_id for note in await repo.pending_notes(41)], ["a1b2c3d4"])
            finally:
                if isinstance(repo, MongoRepository):
                    await repo.client.drop_database(settings.database)
                await repo.close()


class NoteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Moonys(Settings("offline", "m!", "", "test", Path(":memory:"), None))
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.cog = self.bot.get_cog("Notes")
        self.now = 1800000000
        self.cog.clock = lambda: self.now

    def note(self, note_id, user=41, trigger=None):
        return NoteReminder(
            note_id,
            user,
            100,
            "Uống nước @everyone",
            trigger or self.now + 30,
            self.now,
        )

    async def test_create_cap_cancel_ownership_and_persistence(self):
        db = self.bot.db
        results = await asyncio.gather(
            *(db.create_note(self.note(f"{i:08x}")) for i in range(20))
        )
        self.assertEqual(sum(results), 15)
        notes = await db.pending_notes(41)
        self.assertEqual(len(notes), 15)
        self.assertFalse(await db.cancel_note(42, notes[0].note_id))
        self.assertTrue(await db.cancel_note(41, notes[0].note_id))
        self.assertFalse(await db.cancel_note(41, notes[0].note_id))
        self.assertEqual(len(await db.pending_notes(41)), 14)
        self.assertEqual((await db.get(UserNotes, 41)).notes[0]["status"], "cancelled")
        self.assertTrue(await db.create_note(self.note("ffffffff")))

    async def test_due_delivery_blocked_dm_and_transient_retry(self):
        db = self.bot.db
        for user in (41, 42, 43):
            await db.create_note(self.note(str(user), user, self.now))
        response = MagicMock(spec=discord.abc.User)
        response.send = AsyncMock()
        blocked = MagicMock(spec=discord.abc.User)
        blocked.send = AsyncMock(
            side_effect=discord.Forbidden(
                MagicMock(status=403, reason="Forbidden"), "closed"
            )
        )
        retry = MagicMock(spec=discord.abc.User)
        retry.send = AsyncMock(side_effect=OSError("network"))
        with (
            patch.object(
                self.bot,
                "get_user",
                side_effect=lambda uid: {41: response, 42: blocked, 43: retry}[uid],
            ),
            patch.object(self.bot, "get_guild", return_value=None),
        ):
            await self.cog.deliver_due()
            await self.cog.deliver_due()
        self.assertEqual(response.send.await_count, 1)
        self.assertEqual(blocked.send.await_count, 1)
        self.assertEqual(retry.send.await_count, 2)
        self.assertEqual((await db.get(UserNotes, 41)).notes[0]["status"], "sent")
        self.assertEqual((await db.get(UserNotes, 42)).notes[0]["status"], "failed_dm")
        self.assertEqual((await db.get(UserNotes, 43)).notes[0]["status"], "pending")

    async def test_claim_is_atomic_and_stale_token_cannot_finish(self):
        db = self.bot.db
        await db.create_note(self.note("abcdef12", trigger=self.now))
        claims = await asyncio.gather(
            *(db.claim_note(41, "abcdef12", str(i), self.now) for i in range(10))
        )
        won = next(note for note in claims if note is not None)
        self.assertEqual(sum(note is not None for note in claims), 1)
        self.assertFalse(await db.cancel_note(41, "abcdef12"))
        self.assertIsNone(await db.claim_note(41, "abcdef12", "new", self.now + 119))
        self.assertIsNotNone(await db.claim_note(41, "abcdef12", "new", self.now + 121))
        self.assertFalse(await db.finish_note(41, "abcdef12", won.claim_token, "sent"))
        self.assertTrue(await db.finish_note(41, "abcdef12", "new", "sent"))

    async def test_missing_user_does_not_retry_or_stop_other_reminders(self):
        db = self.bot.db
        await db.create_note(self.note("missing", 41, self.now))
        await db.create_note(self.note("valid", 42, self.now))
        target = MagicMock(spec=discord.abc.User)
        target.send = AsyncMock()
        error = discord.NotFound(MagicMock(status=404, reason="Not Found"), "unknown user")
        with (
            patch.object(self.bot, "get_user", side_effect=lambda uid: None if uid == 41 else target),
            patch.object(self.bot, "fetch_user", AsyncMock(side_effect=error)) as fetch,
            patch.object(self.bot, "get_guild", return_value=None),
        ):
            await self.cog.deliver_due()
            await self.cog.deliver_due()
        self.assertEqual((await db.get(UserNotes, 41)).notes[0]["status"], "failed_dm")
        self.assertEqual((await db.get(UserNotes, 42)).notes[0]["status"], "sent")
        self.assertEqual(fetch.await_count, 1)
        target.send.assert_awaited_once()

    async def test_prefix_slash_and_grouped_leaderboard(self):
        self.assertLessEqual(len(self.bot.tree.get_commands()), 100)
        group = self.bot.tree.get_command("note")
        self.assertEqual(
            {cmd.name for cmd in group.commands}, {"add", "list", "cancel"}
        )
        self.assertIsNotNone(
            self.bot.tree.get_command("fun").get_command("leaderboard")
        )
        self.assertEqual(self.bot.get_command("bxh").name, "leaderboard")
        cmd = self.bot.get_command("note add")
        self.assertEqual(cmd.extras["category"], "UTILITY")
        ctx = MagicMock(spec=commands.Context)
        ctx.bot, ctx.command = self.bot, cmd
        ctx.interaction = None
        ctx.view = StringView("1h30m Uống nước")
        ctx.message = MagicMock(spec=discord.Message)
        ctx.message.attachments = []
        await cmd._parse_arguments(ctx)
        self.assertEqual(ctx.args[-1], "1h30m")
        self.assertEqual(ctx.kwargs["content"], "Uống nước")
        self.assertEqual(self.bot.get_command("note").name, "note")

    async def test_command_create_list_cancel(self):
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = MagicMock(spec=discord.Guild, id=100)
        ctx.author = MagicMock(id=41)
        ctx.interaction = None
        ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
        await self.cog.add.callback(self.cog, ctx, "1h30m", content="Uống nước")
        notes = await self.bot.db.pending_notes(41)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].trigger_at, self.now + 5400)
        self.assertEqual(notes[0].content, "Uống nước")
        await self.cog.list_notes.callback(self.cog, ctx)
        with self.assertRaises(Problem):
            ctx.author.id = 42
            await self.cog.cancel.callback(self.cog, ctx, notes[0].note_id)
        ctx.author.id = 41
        await self.cog.cancel.callback(self.cog, ctx, notes[0].note_id)
        self.assertEqual(await self.bot.db.pending_notes(41), [])


if __name__ == "__main__":
    unittest.main()
