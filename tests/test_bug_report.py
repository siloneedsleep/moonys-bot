from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView

from bot.cogs.bug_report import BugReporter, extract_valid_screenshot_url
from bot.cogs.help import discover_commands
from bot.config import BUG_REPORT_FALLBACK_CHANNEL_ID, Settings
from bot.database.adapter import open_repository
from bot.database.models import BugReport
from bot.main import Moonys
from bot.ui.bug_report_v2 import (
    BugReportAcceptButton,
    BugReportRejectButton,
    BugReportRejectModal,
)
from bot.ui.v2_factory import V2Palette, extract_v2_text
from bot.utils.discord_io import Problem

PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")


def _collect_buttons(view: discord.ui.LayoutView) -> dict[str, discord.ui.Button]:
    buttons: dict[str, discord.ui.Button] = {}
    for child in view.walk_children():
        inner = child.item if isinstance(child, discord.ui.DynamicItem) else child
        if isinstance(inner, discord.ui.Button) and inner.custom_id:
            buttons[inner.custom_id] = inner
    return buttons


class BugReportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "bug_report.db"
        self.settings = Settings(
            "offline", "m!", "", "test", self.db_path, None, owner_id=1234
        )
        self.assertEqual(BUG_REPORT_FALLBACK_CHANNEL_ID, 1578032712822825140)
        self.assertEqual(
            self.settings.bug_report_fallback_channel_id, 1578032712822825140
        )

        self.bot = Moonys(self.settings)
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(return_value=False)

        self.guild = MagicMock(spec=discord.Guild, id=100, owner_id=909, icon=None)
        self.guild.name = "Moonys Community"

        self.owner_user = MagicMock(spec=discord.User, id=1234)
        self.owner_user.send = AsyncMock()

        self.reporter_user = MagicMock(spec=discord.User, id=777)
        self.reporter_user.send = AsyncMock()

        self.fallback_channel = MagicMock(
            spec=discord.TextChannel, id=BUG_REPORT_FALLBACK_CHANNEL_ID
        )
        self.fallback_channel.send = AsyncMock()

        users = {1234: self.owner_user, 777: self.reporter_user}
        self.bot.get_user = MagicMock(side_effect=lambda uid: users.get(uid))
        self.bot.fetch_user = AsyncMock(side_effect=lambda uid: users.get(uid))
        self.bot.get_channel = MagicMock(
            side_effect=lambda cid: (
                self.fallback_channel
                if cid == BUG_REPORT_FALLBACK_CHANNEL_ID
                else None
            )
        )
        self.bot.fetch_channel = AsyncMock(
            side_effect=lambda cid: (
                self.fallback_channel
                if cid == BUG_REPORT_FALLBACK_CHANNEL_ID
                else None
            )
        )
        self.cog = self.bot.cog(BugReporter)

    def _make_dm_interaction(self, user_id: int = 1234) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild = None
        inter.guild_id = None
        inter.user = MagicMock(spec=discord.User, id=user_id)
        inter.response.is_done.return_value = False
        inter.response.defer = AsyncMock()
        inter.response.send_message = AsyncMock()
        inter.response.send_modal = AsyncMock()
        inter.followup.send = AsyncMock()
        inter.edit_original_response = AsyncMock()
        return inter

    async def test_sqlite_crud_roundtrip_and_attachment_filter(self) -> None:
        repo = await open_repository(self.settings)
        try:
            item = BugReport(
                guild_id=100,
                report_id="BUG-A1B2C3",
                guild_name="Moonys Server",
                origin_channel_id=201,
                reporter_id=777,
                reporter_name="tester",
                target="/giftbox",
                description="Không hiện hộp quà khi bấm nhanh",
                screenshot_url="https://cdn.discordapp.com/attachments/1/2/bug.png",
                created_at=1700000000.0,
            )
            saved = await repo.create_bug_report(item)
            self.assertEqual(saved.report_id, "BUG-A1B2C3")
            self.assertEqual(saved.status, "pending")

            loaded = await repo.get_bug_report("BUG-A1B2C3")
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.guild_id, 100)
            self.assertEqual(loaded.reporter_id, 777)
            self.assertEqual(loaded.target, "/giftbox")
            self.assertEqual(
                loaded.screenshot_url,
                "https://cdn.discordapp.com/attachments/1/2/bug.png",
            )

            rejected = await repo.update_bug_report_status(
                "BUG-A1B2C3",
                "rejected",
                owner_note="Không đủ thông tin tái hiện",
                resolved_at=1700000500.0,
            )
            assert rejected is not None
            self.assertEqual(rejected.status, "rejected")
            self.assertEqual(rejected.owner_note, "Không đủ thông tin tái hiện")
            self.assertEqual(rejected.resolved_at, 1700000500.0)
        finally:
            await repo.close()

        valid_img = MagicMock(
            spec=discord.Attachment,
            content_type="image/png",
            url="https://cdn.discordapp.com/attachments/1/2/err.png",
        )
        non_img = MagicMock(
            spec=discord.Attachment,
            content_type="application/pdf",
            url="https://cdn.discordapp.com/attachments/1/2/doc.pdf",
        )
        self.assertEqual(
            extract_valid_screenshot_url(valid_img),
            "https://cdn.discordapp.com/attachments/1/2/err.png",
        )
        self.assertIsNone(extract_valid_screenshot_url(non_img))
        self.assertIsNone(extract_valid_screenshot_url(None))

    async def test_report_bug_command_sends_owner_dm_and_enforces_cooldown(self) -> None:
        registered = set(self.bot._connection._view_store._dynamic_items.values())
        self.assertIn(BugReportAcceptButton, registered)
        self.assertIn(BugReportRejectButton, registered)

        discovered = discover_commands(self.bot)
        self.assertIn("report bug", discovered)

        # Verify prefix parser (`m!report bug /voiceai Lỗi mất âm thanh khi đổi phòng`)
        bug_cmd = self.cog.bug
        prefix_ctx = MagicMock(spec=commands.Context)
        prefix_ctx.cog = self.cog
        prefix_ctx.interaction = None
        prefix_ctx.message = MagicMock(spec=discord.Message, attachments=[])
        prefix_ctx.view = StringView("/voiceai Lỗi mất âm thanh khi đổi phòng")
        await bug_cmd._parse_arguments(prefix_ctx)
        self.assertEqual(prefix_ctx.kwargs["target"], "/voiceai")
        self.assertEqual(
            prefix_ctx.kwargs["description"], "Lỗi mất âm thanh khi đổi phòng"
        )

        # Invoke `/report bug` as slash interaction
        reporter_member = MagicMock(spec=discord.Member, id=777)
        reporter_member.__str__.return_value = "linh#0001"
        reporter_member.display_avatar = MagicMock(
            url="https://cdn.discordapp.com/avatars/777/av.png"
        )
        slash_inter = MagicMock(spec=discord.Interaction)
        slash_inter.response.is_done.return_value = False
        slash_inter.response.defer = AsyncMock()
        slash_inter.followup.send = AsyncMock()

        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = MagicMock(id=201)
        ctx.author = reporter_member
        ctx.interaction = slash_inter
        ctx.send = AsyncMock()

        self.cog.clock = lambda: 2000.0
        screenshot = MagicMock(
            spec=discord.Attachment,
            content_type="image/webp",
            url="https://cdn.discordapp.com/attachments/10/20/screen.webp",
        )
        await self.cog.bug.callback(
            self.cog,
            ctx,
            target="/giftbox",
            description="Mở hộp quà bị treo 3 giây",
            screenshot=screenshot,
        )

        slash_inter.response.defer.assert_awaited_once_with(ephemeral=True)
        self.owner_user.send.assert_awaited_once()
        owner_dm_kwargs = self.owner_user.send.await_args.kwargs
        self.assertNotIn("content", owner_dm_kwargs)
        self.assertNotIn("embed", owner_dm_kwargs)
        owner_card = owner_dm_kwargs["view"]
        self.assertIsInstance(owner_card, discord.ui.LayoutView)
        owner_text = extract_v2_text(owner_card)
        self.assertIn("🟡 CHỜ XỬ LÝ", owner_text)
        self.assertIn("/giftbox", owner_text)
        self.assertIn("Mở hộp quà bị treo 3 giây", owner_text)

        btns = _collect_buttons(owner_card)
        self.assertEqual(len(btns), 2)
        accept_cid = next(cid for cid in btns if cid.startswith("bugrep:accept:"))
        report_id = accept_cid.split(":")[-1]
        self.assertIn(f"bugrep:reject:{report_id}", btns)

        # Reporter received ephemeral SUCCESS confirmation card
        confirm_kwargs = ctx.send.await_args.kwargs
        self.assertTrue(confirm_kwargs["ephemeral"])
        self.assertIn(report_id, extract_v2_text(confirm_kwargs["view"]))

        # Immediate repeat within 60s triggers cooldown Problem
        self.cog.clock = lambda: 2015.0
        with self.assertRaises(Problem):
            await self.cog.bug.callback(
                self.cog,
                ctx,
                target="/giftbox",
                description="Spam lần 2",
                screenshot=None,
            )

    async def test_accept_dm_open_and_forbidden_fallback_and_duplicate_guard(self) -> None:
        # Case A: Accept when reporter DM is open
        r1 = await self.bot.db.create_bug_report(
            BugReport(
                guild_id=100,
                report_id="BUG-111AAA",
                guild_name="Moonys Community",
                origin_channel_id=201,
                reporter_id=777,
                target="/winter",
                description="Nút BXH chưa đổi màu",
                created_at=1000.0,
            )
        )

        # Non-owner click denied ephemerally
        intruder_inter = self._make_dm_interaction(user_id=9999)
        accept_match = BugReportAcceptButton.__discord_ui_compiled_template__.fullmatch(
            f"bugrep:accept:{r1.report_id}"
        )
        assert accept_match is not None
        accept_btn = await BugReportAcceptButton.from_custom_id(
            intruder_inter,
            discord.ui.Button(custom_id=f"bugrep:accept:{r1.report_id}"),
            accept_match,
        )
        await accept_btn.callback(intruder_inter)
        intruder_inter.response.send_message.assert_awaited_once()
        self.assertEqual(
            (await self.bot.db.get_bug_report(r1.report_id)).status,  # type: ignore[union-attr]
            "pending",
        )

        # Owner accepts -> delivered via reporter DM
        owner_inter = self._make_dm_interaction(user_id=1234)
        await accept_btn.callback(owner_inter)
        owner_inter.response.defer.assert_awaited_once()
        self.reporter_user.send.assert_awaited_once()
        dm_view = self.reporter_user.send.await_args.kwargs["view"]
        self.assertIn("Báo Cáo Lỗi Đã Được Tiếp Nhận", extract_v2_text(dm_view))
        self.assertIn("<@777>", extract_v2_text(dm_view))

        edited_owner_view = owner_inter.edit_original_response.await_args.kwargs["view"]
        self.assertIn("🟢 ĐÃ TIẾP NHẬN YÊU CẦU", extract_v2_text(edited_owner_view))
        for b in _collect_buttons(edited_owner_view).values():
            self.assertTrue(b.disabled)

        # Duplicate click on already-accepted report is blocked ephemerally
        dup_inter = self._make_dm_interaction(user_id=1234)
        await accept_btn.callback(dup_inter)
        dup_inter.response.send_message.assert_awaited_once()
        self.assertTrue(dup_inter.response.send_message.await_args.kwargs["ephemeral"])
        self.assertEqual(self.reporter_user.send.await_count, 1)

        # Case B: Reporter closed DMs (Forbidden) -> falls back to channel 1578032712822825140 with LayoutView only
        r2 = await self.bot.db.create_bug_report(
            BugReport(
                guild_id=100,
                report_id="BUG-222BBB",
                guild_name="Moonys Community",
                origin_channel_id=201,
                reporter_id=777,
                target="/marry",
                description="Không hiển thị nhẫn",
                created_at=1100.0,
            )
        )
        fake_resp = MagicMock(status=403, reason="Forbidden")
        self.reporter_user.send = AsyncMock(
            side_effect=discord.Forbidden(fake_resp, "Cannot send messages to this user")
        )
        btn2 = BugReportAcceptButton(r2.report_id)
        owner_inter2 = self._make_dm_interaction(user_id=1234)
        await btn2.callback(owner_inter2)

        self.fallback_channel.send.assert_awaited_once()
        fb_kwargs = self.fallback_channel.send.await_args.kwargs
        self.assertNotIn("content", fb_kwargs)
        self.assertNotIn("embed", fb_kwargs)
        self.assertNotIn("embeds", fb_kwargs)
        self.assertIsInstance(fb_kwargs["view"], discord.ui.LayoutView)
        self.assertIn("<@777>", extract_v2_text(fb_kwargs["view"]))
        edited2 = owner_inter2.edit_original_response.await_args.kwargs["view"]
        self.assertIn(
            f"<#{BUG_REPORT_FALLBACK_CHANNEL_ID}>", extract_v2_text(edited2)
        )

    async def test_reject_modal_reason_and_dm_to_channel_fallback(self) -> None:
        r3 = await self.bot.db.create_bug_report(
            BugReport(
                guild_id=100,
                report_id="BUG-333CCC",
                guild_name="Moonys Community",
                origin_channel_id=201,
                reporter_id=777,
                target="/snowball",
                description="Ném hụt vẫn muốn nhận tiền",
                created_at=1200.0,
            )
        )

        reject_match = BugReportRejectButton.__discord_ui_compiled_template__.fullmatch(
            f"bugrep:reject:{r3.report_id}"
        )
        assert reject_match is not None
        click_inter = self._make_dm_interaction(user_id=1234)
        reject_btn = await BugReportRejectButton.from_custom_id(
            click_inter,
            discord.ui.Button(custom_id=f"bugrep:reject:{r3.report_id}"),
            reject_match,
        )
        await reject_btn.callback(click_inter)
        click_inter.response.send_modal.assert_awaited_once()
        modal: BugReportRejectModal = click_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, BugReportRejectModal)

        # Reporter has closed DMs -> rejection reason delivered to fallback channel 1578032712822825140
        fake_resp = MagicMock(status=403, reason="Forbidden")
        self.reporter_user.send = AsyncMock(
            side_effect=discord.Forbidden(fake_resp, "Cannot send messages to this user")
        )
        modal.reason_input._value = "Đây là cơ chế chuẩn của game (20% tỉ lệ né đòn)."
        modal_inter = self._make_dm_interaction(user_id=1234)
        await modal.on_submit(modal_inter)

        modal_inter.response.defer.assert_awaited_once()
        stored = await self.bot.db.get_bug_report("BUG-333CCC")
        assert stored is not None
        self.assertEqual(stored.status, "rejected")
        self.assertEqual(
            stored.owner_note, "Đây là cơ chế chuẩn của game (20% tỉ lệ né đòn)."
        )

        self.fallback_channel.send.assert_awaited_once()
        fb_kwargs = self.fallback_channel.send.await_args.kwargs
        self.assertNotIn("content", fb_kwargs)
        fb_view = fb_kwargs["view"]
        fb_text = extract_v2_text(fb_view)
        self.assertIn("Báo Cáo Lỗi Bị Từ Chối", fb_text)
        self.assertIn("Đây là cơ chế chuẩn của game (20% tỉ lệ né đòn).", fb_text)
        accent_col = fb_view.children[0].accent_colour
        accent_int = accent_col.value if hasattr(accent_col, "value") else int(accent_col)
        self.assertEqual(accent_int, int(V2Palette.DANGER))

        edited_dm = modal_inter.edit_original_response.await_args.kwargs["view"]
        dm_text = extract_v2_text(edited_dm)
        self.assertIn("🔴 ĐÃ TỪ CHỐI YÊU CẦU", dm_text)
        self.assertIn("Đây là cơ chế chuẩn của game", dm_text)
        for b in _collect_buttons(edited_dm).values():
            self.assertTrue(b.disabled)

    def test_locale_parity(self) -> None:
        vi = json.loads(Path("bot/locales/vi.json").read_text(encoding="utf-8"))
        en = json.loads(Path("bot/locales/en.json").read_text(encoding="utf-8"))
        self.assertEqual(set(vi.keys()), set(en.keys()))
        bug_keys = [
            k
            for k in vi
            if k.startswith("bugrep.") or k in {"help.cmd.report", "help.cmd.report_bug"}
        ]
        self.assertGreaterEqual(len(bug_keys), 15)
        for key in bug_keys:
            self.assertEqual(
                set(PLACEHOLDER_RE.findall(vi[key])),
                set(PLACEHOLDER_RE.findall(en[key])),
                f"Placeholder mismatch on {key}",
            )


if __name__ == "__main__":
    unittest.main()
