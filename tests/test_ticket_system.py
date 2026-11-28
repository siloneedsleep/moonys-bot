from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock

from bot.config import Settings
from bot.database.adapter import open_repository
from bot.database.models import TicketCategoryItem, TicketRecord
from bot.services.ticket_service import transition_ticket, validate_creation
from bot.utils.ticket_transcript import (
    build_ticket_transcript,
    format_content,
    safe_url,
)


class TicketPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_transitions_permissions_and_creation_limits(self):
        with TemporaryDirectory() as directory:
            repo = await open_repository(Settings("offline", "m!", "", "test", Path(directory) / "db.sqlite3", None))
            try:
                config = await repo.get_ticket_config(11)
                config.blacklisted_user_ids = [9]
                with self.assertRaises(ValueError):
                    validate_creation(config, 9, 0)
                with self.assertRaises(ValueError):
                    validate_creation(config, 8, 2)
                record = TicketRecord(11, 123, opener_id=8)
                await repo.create_ticket_record(record)
                with self.assertRaises(ValueError):
                    await transition_ticket(repo, 11, 123, 8, "claim", staff=False)
                claimed = await transition_ticket(repo, 11, 123, 7, "claim", staff=True, now=100)
                self.assertEqual((claimed.claimed_by_id, claimed.claimed_at), (7, 100))
                with self.assertRaises(ValueError):
                    await transition_ticket(repo, 11, 123, 6, "unclaim", staff=True)
                closed = await transition_ticket(repo, 11, 123, 8, "close", staff=False, now=110)
                self.assertEqual(closed.status, "closed")
                reopened = await transition_ticket(repo, 11, 123, 7, "reopen", staff=True)
                self.assertEqual(reopened.status, "open")
                await transition_ticket(repo, 11, 123, 7, "close", staff=True)
                with self.assertRaises(ValueError):
                    await transition_ticket(repo, 11, 123, 7, "delete", staff=True)
                rated = await transition_ticket(repo, 11, 123, 8, "rate", staff=False, rating=5)
                self.assertEqual(rated.rating, 5)
                with self.assertRaises(ValueError):
                    await transition_ticket(repo, 11, 123, 8, "rate", staff=False, rating=4)
                rated.transcript_saved = True
                await repo.update_ticket_record(rated)
                self.assertEqual((await transition_ticket(repo, 11, 123, 7, "delete", staff=True)).status, "deleted")
            finally:
                await repo.close()

    async def test_config_records_counters_and_stats(self):
        with TemporaryDirectory() as directory:
            settings = Settings("offline", "m!", "", "test", Path(directory) / "ticket.sqlite3", None)
            repo = await open_repository(settings)
            try:
                config = await repo.get_ticket_config(11)
                self.assertEqual(len(config.categories), 4)
                config.categories.append(TicketCategoryItem("extra", "Khác", "Test"))
                await repo.upsert_ticket_config(config)
                counters = await asyncio.gather(*(repo.increment_ticket_counter(11) for _ in range(20)))
                self.assertEqual(sorted(counters), list(range(1, 21)))
                await repo.upsert_ticket_config(config)
                self.assertEqual((await repo.get_ticket_config(11)).ticket_counter, 20)
                record = TicketRecord(11, 123, ticket_number=1, channel_id=55, opener_id=8, category_key="support")
                await repo.create_ticket_record(record)
                with self.assertRaises(ValueError):
                    await repo.create_ticket_record(record)
                self.assertEqual((await repo.get_ticket_by_id(11, record.ticket_id)).channel_id, 55)
                self.assertIsNone(await repo.get_ticket_by_id(12, record.ticket_id))
                self.assertEqual((await repo.get_ticket_by_channel(11, 55)).opener_id, 8)
                self.assertEqual(len(await repo.list_open_tickets_for_user(11, 8)), 1)
                record.status, record.claimed_by_id, record.closed_by_id, record.rating = "closed", 7, 7, 5
                await repo.update_ticket_record(record)
                stats = await repo.get_ticket_stats(11)
                self.assertEqual((stats["total"], stats["open"], stats["closed"], stats["average_rating"]), (1, 0, 1, 5))
                self.assertEqual(stats["resolved"], {7: 1})
            finally:
                await repo.close()
            repo = await open_repository(settings)
            try:
                self.assertEqual((await repo.get_ticket_config(11)).categories[-1].key, "extra")
                self.assertEqual((await repo.get_ticket_by_id(11, record.ticket_id)).status, "closed")
            finally:
                await repo.close()


class TicketTranscriptTests(unittest.IsolatedAsyncioTestCase):
    async def test_escaping_and_components(self):
        guild = MagicMock(name="guild")
        guild.name = '<script>alert("guild")</script>'
        guild.get_member.return_value = None
        author = SimpleNamespace(display_name="<script>x</script>", bot=False, roles=[], display_avatar=None)
        message = SimpleNamespace(author=author, created_at=datetime(2026, 1, 1, tzinfo=UTC),
                                  clean_content='<script>alert("x")</script>', embeds=[], attachments=[],
                                  components=[SimpleNamespace(to_dict=lambda: {"type": 17, "components": [{"type": 10, "content": "<b>card</b>"}]})])
        async def history(**kwargs):
            yield message
        channel = SimpleNamespace(guild=guild, history=history)
        ticket = TicketRecord(11, 123, ticket_number=4, opener_id=8, created_at=1767225600, category_key="support")
        file, count = await build_ticket_transcript(channel, ticket)
        document = file.fp.getvalue().decode("utf-8")
        self.assertEqual(count, 1)
        self.assertEqual(file.filename, "ticket-0004-000000007b.html")
        self.assertNotIn('<script>alert("x")</script>', document)
        self.assertIn("&lt;script&gt;", document)
        self.assertIn("&lt;b&gt;card&lt;/b&gt;", document)
        self.assertIn("07:00:00 UTC+7", document)
        self.assertEqual(safe_url("javascript:alert(1)"), "")
        self.assertEqual(format_content("**safe** `<img>` *yes*"), "<strong>safe</strong> <code>&lt;img&gt;</code> <em>yes</em>")
