from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.update_tracker import UpdateTracker
from bot.config import Settings
from bot.database.adapter import open_repository
from bot.database.models import UpdateProgressRecord
from bot.services.gemini_service import GeminiError
from bot.services.update_tracker import (
    generate_release,
    parse_release_draft,
    parse_update_duration,
    progress_interval,
    progress_percent,
    render_update_progress_block,
)
from bot.ui.update_tracker_v2 import UpdateDraftModal, UpdatePreview, update_card
from bot.ui.v2_factory import extract_v2_text
from bot.utils.discord_io import RankDenied
from bot.utils.security_helpers import Locks


class UpdateMathTests(unittest.TestCase):
    def test_duration_and_bounds(self) -> None:
        for value, expected in (("45s", 45), ("15m", 900), ("1h30m", 5400), ("1d", 86400), ("7d", 604800)):
            self.assertEqual(parse_update_duration(value), expected)
        for value in ("", "14s", "8d", "1w", "-5m", "1h??", "15", "9" * 120 + "s"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_update_duration(value)

    def test_parse_json_and_fallback(self) -> None:
        raw = json.dumps({"release_name": "🌙 Moonys v3", "tagline": "Xin chào", "new_features": ["A"], "improvements": ["B"], "bug_fixes": ["C"], "footer_note": "Cảm ơn"}, ensure_ascii=False)
        draft = parse_release_draft("```json\n" + raw + "\n```")
        self.assertEqual(draft.release_name, "🌙 Moonys v3")
        self.assertIn("✨ Tính năng mới", draft.body())
        self.assertIn("Sửa lỗi", draft.body())
        fallback = parse_release_draft("- Sửa A\n- Thêm B", "v2")
        self.assertEqual(fallback.release_name, "🌙 Moonys v2")
        self.assertEqual(fallback.improvements, ["Sửa A", "Thêm B"])
        self.assertNotIn("@everyone", parse_release_draft('{"tagline":"@everyone hi"}').body())

    def test_progress_and_pacing_boundaries(self) -> None:
        record = UpdateProgressRecord(1, 1, started_at=100, end_at=200)
        for now, expected in ((0, 0), (100, 0), (150, 50), (200, 100), (300, 100)):
            self.assertEqual(progress_percent(record, now), expected)
        self.assertEqual([progress_interval(x) for x in (60, 61, 900, 901, 7200, 7201)], [4, 12, 12, 45, 45, 180])
        for now, percent in ((100, "0%"), (150, "50%"), (200, "100%")):
            block = render_update_progress_block(record, now)
            self.assertIn(percent, block)
            self.assertEqual(sum(block.count(ch) for ch in ("▰", "▱", "◈")), 20)
        record.status, record.stopped_at = "cancelled", 150
        self.assertEqual(progress_percent(record, 1000), 50)
        self.assertIn("đã được hủy", render_update_progress_block(record, 1000))


class UpdateFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        settings = Settings("offline", "m!", "", "test", Path(self.tmp.name) / "test.db", None, owner_id=1234)
        self.repo = await open_repository(settings)
        self.addAsyncCleanup(self.repo.close)
        self.channel = MagicMock(spec=discord.TextChannel, id=201)
        self.message = MagicMock(spec=discord.Message, id=301)
        self.message.edit = AsyncMock()
        self.channel.fetch_message = AsyncMock(return_value=self.message)
        self.guild = MagicMock(spec=discord.Guild, id=100, owner_id=909, icon=None)
        self.guild.get_channel.return_value = self.channel
        self.bot = SimpleNamespace(db=self.repo, settings=settings, locks=Locks(), get_guild=lambda _: self.guild, is_owner=AsyncMock(return_value=False))
        self.cog = UpdateTracker(self.bot)
        self.cog.clock = lambda: 200.0

    async def test_gemini_failures_and_prompt(self) -> None:
        result = json.dumps({"release_name": "Moonys X", "new_features": ["Tính năng"]}, ensure_ascii=False)
        with patch("bot.services.update_tracker.generate_status_text", AsyncMock(return_value=result)) as call:
            draft = await generate_release("key", "gemini-3.1-pro-preview", "", "ghi chú", "")
        self.assertEqual(draft.release_name, "Moonys X")
        self.assertIn("ghi chú", call.await_args.args[2])
        with patch("bot.services.update_tracker.generate_status_text", AsyncMock(side_effect=GeminiError("ask.quota"))), self.assertRaises(GeminiError) as error:
            await generate_release("key", "model", "", "ghi chú", "")
        self.assertEqual(error.exception.key, "ask.quota")

    async def test_sqlite_roundtrip_and_recovery_final_edit(self) -> None:
        record = UpdateProgressRecord(100, 123, channel_id=201, message_id=301, creator_id=1234,
            release_name="Moonys", body_markdown="Nội dung", started_at=100, end_at=200)
        await self.repo.create_update_progress(record)
        loaded = await self.repo.get_update_progress(100, record.tracker_id)
        self.assertEqual(loaded.creator_id, 1234)
        await self.cog.run_tracker(100, record.tracker_id)
        loaded = await self.repo.get_update_progress(100, record.tracker_id)
        self.assertEqual(loaded.status, "completed")
        self.assertFalse(loaded.render_pending)
        view = self.message.edit.await_args.kwargs["view"]
        self.assertIsInstance(view, discord.ui.LayoutView)
        self.assertIn("100%", extract_v2_text(view))
        self.assertNotIn("content", self.message.edit.await_args.kwargs)

    async def test_launcher_keeps_invoker_lock_and_uses_v2(self) -> None:
        from bot.ui.command_errors_v2 import locked_launcher

        view = locked_launcher("T", "Nội dung", discord.ui.Button(label="Mở"), author_id=1234, root="update")
        intruder = MagicMock(spec=discord.Interaction)
        intruder.user = MagicMock(spec=discord.Member, id=55)
        intruder.response.is_done.return_value = False
        intruder.response.send_message = AsyncMock()
        self.assertFalse(await view.interaction_check(intruder))
        kwargs = intruder.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertIsInstance(kwargs["view"], discord.ui.LayoutView)
        owner = MagicMock(spec=discord.Interaction)
        owner.user = MagicMock(spec=discord.Member, id=1234)
        self.assertTrue(await view.interaction_check(owner))

    async def test_permission_errors_use_private_v2_cards(self) -> None:
        from bot.ui.command_errors_v2 import announcement_command_error

        interaction = MagicMock(spec=discord.Interaction)
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()
        await announcement_command_error(interaction, RankDenied("Owner BOT"), "update")
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertIsInstance(kwargs["view"], discord.ui.LayoutView)
        self.assertIn("Chỉ Owner BOT", extract_v2_text(kwargs["view"]))
        self.assertNotIn("embed", kwargs)

    async def test_guild_owner_alone_cannot_finish(self) -> None:
        ctx = MagicMock(spec=discord.ext.commands.Context)
        ctx.guild = self.guild
        ctx.author = MagicMock(spec=discord.Member, id=909)
        with self.assertRaises(RankDenied):
            await self.cog.stop_tracker(ctx, "0000000001", "completed")

    async def test_modal_generates_ephemeral_preview_for_bot_owner(self) -> None:
        modal = UpdateDraftModal(self.cog, 1234, 201, None, None, 60)
        modal.version._value = "v2"
        modal.notes._value = "Sửa lỗi và thêm chức năng"
        modal.impact._value = ""
        modal.when._value = ""
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = self.guild
        interaction.user = MagicMock(spec=discord.Member, id=1234)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock(return_value=self.message)
        with patch("bot.ui.update_tracker_v2.generate_release", AsyncMock(return_value=parse_release_draft("Nội dung"))) as generate, patch("bot.ui.update_tracker_v2.guild_lang", AsyncMock(return_value="vi")):
            await modal.on_submit(interaction)
        self.assertEqual(generate.await_args.args[2], "v2")
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
        self.assertIsInstance(interaction.followup.send.await_args.kwargs["view"], UpdatePreview)

    async def test_transient_final_edit_is_retryable(self) -> None:
        record = UpdateProgressRecord(100, 888, channel_id=201, message_id=301, release_name="A", body_markdown="B", started_at=100, end_at=200, status="completed", render_pending=True)
        await self.repo.create_update_progress(record)
        response = MagicMock(status=500, reason="server error")
        self.message.edit.side_effect = [discord.HTTPException(response, "temporary"), None]
        self.assertFalse(await self.cog.refresh(record))
        self.assertTrue((await self.repo.get_update_progress(100, record.tracker_id)).render_pending)
        self.assertTrue(await self.cog.refresh(record))
        self.assertFalse((await self.repo.get_update_progress(100, record.tracker_id)).render_pending)

    async def test_publish_saves_id_and_sends_v2(self) -> None:
        self.message.jump_url = "https://discord.com/channels/100/201/301"
        self.channel.send = AsyncMock(return_value=self.message)
        preview = UpdatePreview(self.cog, self.guild, 1234, 201, None, None, 60,
            parse_release_draft("Nội dung"), "", "ghi chú", "", "vi")
        with patch.object(self.cog, "start_task") as start:
            record, sent = await self.cog.publish(preview)
        self.assertEqual(sent.id, 301)
        self.assertEqual((await self.repo.get_update_progress(100, record.tracker_id)).message_id, 301)
        self.assertIsInstance(self.channel.send.await_args.kwargs["view"], discord.ui.LayoutView)
        self.assertNotIn("content", self.channel.send.await_args.kwargs)
        start.assert_called_once()

    async def test_layout_and_preview_limits(self) -> None:
        record = UpdateProgressRecord(100, 3, release_name="T", body_markdown="B" * 2600, started_at=100, end_at=200)
        for status, now in (("running", 100), ("running", 185), ("completed", 200), ("cancelled", 150)):
            record.status = status
            view = update_card(record, self.guild, now)
            self.assertIsInstance(view, discord.ui.LayoutView)
            self.assertLessEqual(view.total_children_count, 40)
            self.assertIn("%", extract_v2_text(view))
        preview = UpdatePreview(self.cog, self.guild, 1234, 201, None, None, 60,
            parse_release_draft("Nội dung"), "", "ghi chú", "", "vi")
        self.assertLessEqual(preview.total_children_count, 40)


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_slash_limit_aliases_and_help_permissions(self) -> None:
        from bot.cogs.help import can_view_command, discover_commands
        from bot.main import Moonys

        bot = Moonys(Settings("offline", "m!", "", "test", Path(":memory:"), None, owner_id=1234))
        async with bot:
            with patch.object(bot.tree, "sync", AsyncMock(return_value=[])):
                await bot.setup_hook()
            self.assertEqual(len(bot.tree.get_commands()), 100)
            self.assertEqual({command.name for command in bot.tree.get_command("update").commands}, {"start", "finish", "cancel"})
            self.assertEqual({command.name for command in bot.tree.get_command("vote").commands}, {"create", "end", "list", "delete"})
            self.assertIsNotNone(bot.tree.get_command("rankcard"))
            self.assertIsNotNone(bot.tree.get_command("levels"))
            self.assertIsNotNone(bot.get_command("rankcard"))
            self.assertIsNotNone(bot.get_command("ranktop"))
            for name in ("quest", "checklist", "my", "pray", "curse"):
                self.assertIsNotNone(bot.tree.get_command("fun").get_command(name))
                self.assertIsNotNone(bot.get_command(name))
            for name in ("booster", "boosters", "rank", "rankcard", "levels", "levelconfig", "leveladmin"):
                self.assertIsNotNone(bot.tree.get_command(name))
            for alias in ("level", "lvl", "xp"):
                self.assertIs(bot.get_command(alias), bot.get_command("rank"))
            tokens = [token.lower() for command in bot.commands for token in (command.name, *command.aliases)]
            self.assertEqual(len(tokens), len(set(tokens)))
            infos = discover_commands(bot)
            self.assertEqual(infos["update start"].rank, "OWNER_BOT")
            self.assertEqual(infos["vote create"].rank, "OWNER_SERVER")
            self.assertEqual(infos["booster setup"].rank, "OWNER_SERVER")
            self.assertEqual(infos["leveladmin"].rank, "OWNER_SERVER")
            bot.is_owner = AsyncMock(return_value=False)
            guild = MagicMock(spec=discord.Guild, id=100, owner_id=909)
            owner = MagicMock(spec=discord.Member, id=909, guild=guild)
            bot_owner = MagicMock(spec=discord.Member, id=1234, guild=guild)
            self.assertTrue(await can_view_command(bot, infos["update start"], owner))
            self.assertTrue(await can_view_command(bot, infos["update start"], bot_owner))
            self.assertTrue(await can_view_command(bot, infos["vote create"], owner))
            ctx = MagicMock(spec=discord.ext.commands.Context)
            ctx.bot, ctx.guild, ctx.author = bot, guild, owner
            ctx.command = bot.get_command("leveladmin")
            ctx.interaction = None
            ctx.send = AsyncMock()
            await bot.on_command_error(ctx, RankDenied("Owner Server"))
            self.assertIsInstance(ctx.send.await_args.kwargs["view"], discord.ui.LayoutView)
            self.assertNotIn("embed", ctx.send.await_args.kwargs)

            interaction = MagicMock(spec=discord.Interaction)
            interaction.client, interaction.guild = bot, guild
            interaction.command = bot.tree.get_command("leveladmin")
            interaction.response.is_done.return_value = False
            interaction.response.send_message = AsyncMock()
            await bot.tree.on_error(interaction, RankDenied("Owner Server"))
            self.assertIsInstance(interaction.response.send_message.await_args.kwargs["view"], discord.ui.LayoutView)
            self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])


if __name__ == "__main__":
    unittest.main()
