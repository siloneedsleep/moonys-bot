from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.audit_logs import AuditLogs
from bot.cogs.confession import owner_safe_config
from bot.config import ALLOWED_GUILD_ID
from bot.database.models import (
    AuditLogConfig,
    ConfessionConfig,
    ConfessionEntry,
    PickRolePanel,
)
from bot.services.dashboard_sync import (
    apply_revisions,
    process_confession_job,
    process_one_job,
    process_pickrole_job,
)


class Locks:
    def __init__(self):
        self.items = {}

    def for_key(self, key):
        return self.items.setdefault(key, asyncio.Lock())


class DashboardSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_cache_revisions_are_idempotent_and_guild_scoped(self):
        cog = SimpleNamespace(refresh_cache=AsyncMock())
        bot = SimpleNamespace(
            db=SimpleNamespace(_config={1: object(), 2: object()}),
            get_guild=lambda guild_id: object() if guild_id == 1 else None,
            get_cog=lambda name: cog if name == "AutoResponder" else None,
        )
        seen = {}
        revisions = [
            {"_id": "config/1", "guild_id": 1, "bucket": "config", "revision": "a"},
            {"_id": "autoresponder/1", "guild_id": 1, "bucket": "autoresponder", "revision": "b"},
            {"_id": "config/2", "guild_id": 2, "bucket": "config", "revision": "c"},
        ]
        await apply_revisions(bot, revisions, seen)
        self.assertNotIn(1, bot.db._config)
        self.assertIn(2, bot.db._config)
        await apply_revisions(bot, revisions, seen)
        cog.refresh_cache.assert_awaited_once_with(1)
        self.assertNotIn("config/2", seen)

    async def test_approval_is_not_repeated_when_entry_is_already_handled(self):
        entry = ConfessionEntry(1, 123, author_id=42, status="approved", number=1)
        cog = SimpleNamespace(publish_entry=AsyncMock())
        bot = SimpleNamespace(get_guild=lambda _: object(), get_cog=lambda _: cog, locks=Locks(), db=SimpleNamespace(get_confession_by_id=AsyncMock(return_value=entry)))
        result = await process_confession_job(bot, {"guild_id": 1, "confession_id": "000000007b", "action": "approve"})
        self.assertEqual(result, "Bài đã được xử lý")
        cog.publish_entry.assert_not_awaited()

    async def test_pending_publication_is_not_duplicated_if_recovery_is_uncertain(self):
        entry = ConfessionEntry(1, 123, author_id=42, status="pending", publishing=True)
        cog = SimpleNamespace(publish_entry=AsyncMock(), recover_publication=AsyncMock(return_value=None))
        bot = SimpleNamespace(get_guild=lambda _: object(), get_cog=lambda _: cog, locks=Locks(), db=SimpleNamespace(get_confession_by_id=AsyncMock(return_value=entry)))
        with self.assertRaisesRegex(ValueError, "chưa rõ"):
            await process_confession_job(bot, {"guild_id": 1, "confession_id": "000000007b", "action": "approve"})
        cog.publish_entry.assert_not_awaited()

    async def test_pickrole_updates_discord_before_persisting(self):
        events = []
        message = SimpleNamespace(edit=AsyncMock(side_effect=lambda **_: events.append("discord")))
        channel = MagicMock(spec=discord.TextChannel)
        channel.fetch_message = AsyncMock(return_value=message)
        guild = SimpleNamespace(get_channel=lambda _: channel)
        panel = PickRolePanel(1, 2, channel_id=3, message_id=4)
        db = SimpleNamespace(find=AsyncMock(return_value=panel), save=AsyncMock(side_effect=lambda _: events.append("database")))
        bot = SimpleNamespace(get_guild=lambda _: guild, locks=Locks(), db=db)
        with patch("bot.services.dashboard_sync.panel_view", return_value=object()):
            await process_pickrole_job(bot, {"guild_id": 1, "panel_id": 2, "action": "update", "ui_style": "select", "selection_mode": "unique"})
        self.assertEqual(events, ["discord", "database"])
        self.assertEqual((panel.ui_style, panel.selection_mode), ("select", "unique"))

    async def test_job_claim_is_fenced_when_marking_done(self):
        collection = SimpleNamespace(find_one_and_update=AsyncMock(return_value={"_id": "x", "kind": "pickrole"}), update_one=AsyncMock())
        with patch("bot.services.dashboard_sync.process_pickrole_job", new=AsyncMock(return_value="ok")):
            self.assertTrue(await process_one_job(object(), collection, [1]))
        selector = collection.update_one.await_args.args[0]
        self.assertEqual(selector["_id"], "x")
        self.assertTrue(selector["claim"])

    async def test_owner_stays_exempt_from_external_ban_changes(self):
        cfg = ConfessionConfig(1, banned_user_ids=[42, 43])
        result = await owner_safe_config(object(), SimpleNamespace(owner_id=42), SimpleNamespace(id=42), cfg)
        self.assertEqual(result.banned_user_ids, [43])
        self.assertEqual(cfg.banned_user_ids, [42, 43])

    async def test_audit_log_never_sends_to_public_channel(self):
        permissions = SimpleNamespace(view_channel=True)
        channel = MagicMock(spec=discord.TextChannel)
        channel.permissions_for.return_value = permissions
        guild = SimpleNamespace(id=ALLOWED_GUILD_ID, default_role=object(), get_channel=lambda _: channel)
        config = AuditLogConfig(ALLOWED_GUILD_ID, enabled=True, master_log_channel_id=123)
        cog = AuditLogs(SimpleNamespace(db=SimpleNamespace(get=AsyncMock(return_value=config))))
        with patch("bot.cogs.audit_logs.ComponentV2Factory.send_v2", new=AsyncMock()) as send:
            await cog.emit(guild, "message", "title", "private text")
            send.assert_not_awaited()
            permissions.view_channel = False
            await cog.emit(guild, "message", "title", "private text")
            send.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
