from __future__ import annotations

import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.tet_events import TetEvents, parse_tet_schedule_time
from bot.config import Settings
from bot.database.models import TetScheduledEvent, tet_vn_tz
from bot.main import Moonys
from bot.ui.tet_events_v2 import (
    TetReminderAllButton,
    TetReminderOneButton,
    build_tet_schedule_countdown_view,
)

GUILD_ID = 1516046884609720350
OWNER_ID = 914831312295165982
MEMBER_A = 111000000000000001
MEMBER_B = 111000000000000002


class TetScheduleReminderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "tet_schedule.sqlite3"
        self.settings = Settings(
            "offline", "m!", "", "test", db_path, None, owner_id=OWNER_ID
        )
        self.bot = Moonys(self.settings)
        await self.bot.__aenter__()
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.db = self.bot.db
        self.cog = cast(TetEvents, self.bot.get_cog("TetEvents"))

    async def asyncTearDown(self) -> None:
        await self.bot.__aexit__(None, None, None)
        self.tmp.cleanup()

    async def test_default_tet_2027_schedule_matches_vietnam_calendar(self) -> None:
        schedules = await self.db.ensure_tet_event_schedules(GUILD_ID)
        tz = tet_vn_tz()
        by_key = {ev.event_key: ev for ev in schedules}
        expected = {
            "daugia": datetime(2027, 2, 4, 20, 30, tzinfo=tz),
            "arg": datetime(2027, 2, 5, 23, 0, tzinfo=tz),
            "xongdat": datetime(2027, 2, 6, 0, 0, tzinfo=tz),
            "seduyen": datetime(2027, 2, 7, 20, 0, tzinfo=tz),
        }
        self.assertEqual(set(by_key), set(expected))
        for key, dt in expected.items():
            self.assertEqual(int(by_key[key].start_at), int(dt.timestamp()), key)
            local = datetime.fromtimestamp(by_key[key].start_at, tz)
            self.assertEqual((local.day, local.month, local.year), (dt.day, 2, 2027))
        self.assertEqual(int(by_key["xongdat"].start_at), 1801846800)

        again = await self.db.ensure_tet_event_schedules(GUILD_ID)
        self.assertEqual(len(again), 4)

    async def test_dynamic_item_toggles_persist_subscriptions(self) -> None:
        one = TetReminderOneButton(GUILD_ID, "arg")
        self.assertEqual(one.item.custom_id, f"tetrem:one:{GUILD_ID}:arg")
        match = re.match(TetReminderOneButton.__discord_ui_compiled_template__, one.item.custom_id or "")
        self.assertIsNotNone(match)
        all_btn = TetReminderAllButton(GUILD_ID)
        self.assertEqual(all_btn.item.custom_id, f"tetrem:all:{GUILD_ID}")

        subscribed = await self.cog.toggle_reminder_one(GUILD_ID, MEMBER_A, "arg")
        self.assertTrue(subscribed)
        subs = await self.db.list_tet_reminders(GUILD_ID, user_id=MEMBER_A)
        self.assertEqual([s.event_key for s in subs], ["arg"])

        unsub = await self.cog.toggle_reminder_one(GUILD_ID, MEMBER_A, "arg")
        self.assertFalse(unsub)
        self.assertEqual(await self.db.list_tet_reminders(GUILD_ID, user_id=MEMBER_A), [])

        all_on = await self.cog.toggle_reminder_all(GUILD_ID, MEMBER_B)
        self.assertTrue(all_on)
        counts = await self.db.count_tet_reminders_by_event(GUILD_ID)
        self.assertEqual(sum(counts.values()), 4)
        all_off = await self.cog.toggle_reminder_all(GUILD_ID, MEMBER_B)
        self.assertFalse(all_off)
        self.assertEqual(await self.db.list_tet_reminders(GUILD_ID, user_id=MEMBER_B), [])

        schedules = await self.db.ensure_tet_event_schedules(GUILD_ID)
        view = build_tet_schedule_countdown_view(
            GUILD_ID, schedules, counts, now=schedules[0].start_at - 3600
        )
        self.assertIsInstance(view, discord.ui.LayoutView)

    async def test_watchdog_sends_dm_once_and_falls_back_on_forbidden(self) -> None:
        schedules = await self.db.ensure_tet_event_schedules(GUILD_ID)
        daugia = next(ev for ev in schedules if ev.event_key == "daugia")
        await self.db.set_tet_reminder_subscription(GUILD_ID, "daugia", MEMBER_A, subscribe=True)
        await self.db.set_tet_reminder_subscription(GUILD_ID, "daugia", MEMBER_B, subscribe=True)

        open_user = MagicMock()
        open_user.send = AsyncMock()
        closed_user = MagicMock()
        closed_user.send = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "closed")
        )
        fetch = AsyncMock(side_effect=lambda uid: open_user if uid == MEMBER_A else closed_user)

        with (
            patch.object(self.bot, "fetch_user", fetch),
            patch("bot.cogs.tet_events.DM_SEND_SPACING_SECONDS", 0),
        ):
            now = daugia.start_at - 200
            await self.cog.run_reminder_tick(now=now)
            await self.cog.run_reminder_tick(now=now + 30)
            await self.cog.run_reminder_tick(now=now + 60)

        self.assertEqual(open_user.send.await_count, 1)
        self.assertEqual(closed_user.send.await_count, 1)
        pending = await self.db.list_tet_reminders(
            GUILD_ID, event_key="daugia", only_unnotified=True
        )
        self.assertEqual(pending, [])
        refreshed = {ev.event_key: ev for ev in await self.db.ensure_tet_event_schedules(GUILD_ID)}
        self.assertTrue(refreshed["daugia"].reminded_5m)
        self.assertFalse(refreshed["arg"].reminded_5m)

    async def test_watchdog_posts_closed_dm_fallback_in_channel(self) -> None:
        schedules = await self.db.ensure_tet_event_schedules(GUILD_ID)
        arg = next(ev for ev in schedules if ev.event_key == "arg")
        arg.channel_id = 777
        await self.db.upsert_tet_scheduled_event(arg)
        await self.db.set_tet_reminder_subscription(GUILD_ID, "arg", MEMBER_B, subscribe=True)
        closed_user = MagicMock()
        closed_user.send = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "closed")
        )
        channel = MagicMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        with (
            patch.object(self.bot, "fetch_user", AsyncMock(return_value=closed_user)),
            patch.object(self.bot, "get_channel", MagicMock(return_value=channel)),
            patch("bot.cogs.tet_events.DM_SEND_SPACING_SECONDS", 0),
        ):
            await self.cog.run_reminder_tick(now=arg.start_at - 120)
            await self.cog.run_reminder_tick(now=arg.start_at + 5)
            await self.cog.run_reminder_tick(now=arg.start_at + 35)
        self.assertEqual(channel.send.await_count, 2)
        first_kwargs = channel.send.await_args_list[0].kwargs
        self.assertTrue(first_kwargs["allowed_mentions"].users)

    async def test_reschedule_resets_flags_and_supports_plus_minutes(self) -> None:
        schedules = await self.db.ensure_tet_event_schedules(GUILD_ID)
        xd = next(ev for ev in schedules if ev.event_key == "xongdat")
        xd.reminded_5m = True
        xd.started_notified = True
        await self.db.upsert_tet_scheduled_event(xd)
        await self.db.set_tet_reminder_subscription(GUILD_ID, "xongdat", MEMBER_A, subscribe=True)
        await self.db.mark_tet_reminder_notified(GUILD_ID, "xongdat", MEMBER_A)

        before = float(self.bot.ledger.clock())
        ok, _ = await self.cog.reschedule_event(GUILD_ID, raw_key="xongdat", raw_time="+6m")
        self.assertTrue(ok)
        refreshed = {ev.event_key: ev for ev in await self.db.ensure_tet_event_schedules(GUILD_ID)}
        new_xd = refreshed["xongdat"]
        self.assertAlmostEqual(new_xd.start_at, before + 360, delta=5)
        self.assertFalse(new_xd.reminded_5m)
        self.assertFalse(new_xd.started_notified)
        subs = await self.db.list_tet_reminders(GUILD_ID, event_key="xongdat")
        self.assertFalse(subs[0].notified_5m)

        bad, _ = await self.cog.reschedule_event(GUILD_ID, raw_key="nope", raw_time="+6m")
        self.assertFalse(bad)
        parsed = parse_tet_schedule_time("04/02/2027 20:30", now=0)
        self.assertEqual(int(parsed or 0), int(datetime(2027, 2, 4, 20, 30, tzinfo=tet_vn_tz()).timestamp()))
        self.assertIsNone(parse_tet_schedule_time("ngay mai", now=0))

    async def test_started_announcement_is_not_duplicated(self) -> None:
        ev = TetScheduledEvent(
            guild_id=GUILD_ID,
            event_key="seduyen",
            title="Se Duyên",
            description="UNO",
            start_at=1000.0,
            end_at=5000.0,
            channel_id=888,
        )
        await self.db.upsert_tet_scheduled_event(ev)
        channel = MagicMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        with patch.object(self.bot, "get_channel", MagicMock(return_value=channel)):
            await self.cog.run_reminder_tick(now=1200.0)
            await self.cog.run_reminder_tick(now=1230.0)
        self.assertEqual(channel.send.await_count, 1)
