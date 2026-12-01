from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.update_tracker import UpdateTracker
from bot.config import Settings
from bot.database.models import UpdateDraft
from bot.main import Moonys
from bot.ui.update_tracker_v2 import (
    DRAFT_GONE_MESSAGE,
    DRAFT_OWNER_DENIED,
    UpdateDraftCancelButton,
    UpdateDraftChannelSelect,
    UpdateDraftEditButton,
    UpdateDraftModal,
    UpdateDraftRoleSelect,
    UpdateDraftRunButton,
    UpdateEditModal,
    UpdatePreview,
)
from bot.ui.v2_factory import extract_v2_text


def _collect_custom_ids(view: discord.ui.LayoutView) -> dict[str, discord.ui.Item]:
    found: dict[str, discord.ui.Item] = {}
    for child in view.walk_children():
        cid = getattr(child, "custom_id", None)
        if isinstance(cid, str):
            found[cid] = child
    return found


class UpdatePersistentDraftTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "persistent_update.db"

    def _make_settings(self) -> Settings:
        return Settings(
            "offline",
            "m!",
            "",
            "test",
            self.db_path,
            None,
            owner_id=1234,
        )

    def _mock_guild_and_channels(self) -> tuple[MagicMock, MagicMock, MagicMock, MagicMock]:
        ch_initial = MagicMock(spec=discord.TextChannel, id=201)
        ch_target = MagicMock(spec=discord.TextChannel, id=202)
        sent_msg = MagicMock(
            spec=discord.Message,
            id=501,
            jump_url="https://discord.com/channels/100/202/501",
        )
        sent_msg.edit = AsyncMock()
        ch_initial.send = AsyncMock(return_value=sent_msg)
        ch_target.send = AsyncMock(return_value=sent_msg)
        ch_target.fetch_message = AsyncMock(return_value=sent_msg)

        ping_role = MagicMock(spec=discord.Role, id=305)
        everyone_role = MagicMock(spec=discord.Role, id=100)

        guild = MagicMock(spec=discord.Guild, id=100, owner_id=909, icon=None)
        channels = {201: ch_initial, 202: ch_target}
        roles = {305: ping_role, 100: everyone_role}
        guild.get_channel.side_effect = lambda cid: channels.get(cid)
        guild.fetch_channel = AsyncMock(side_effect=lambda cid: channels.get(cid))
        guild.get_role.side_effect = lambda rid: roles.get(rid)
        return guild, ch_initial, ch_target, sent_msg

    async def test_draft_roundtrip_and_dynamic_items_across_bot_restart(self) -> None:
        guild, _ch_initial, ch_target, _sent_msg = self._mock_guild_and_channels()

        # Phase 1: Bot instance #1 creates the /update draft from modal submission.
        bot1 = Moonys(self._make_settings())
        async with bot1:
            with patch.object(bot1.tree, "sync", AsyncMock(return_value=[])):
                await bot1.setup_hook()
            cog1 = bot1.cog(UpdateTracker)
            cog1.clock = lambda: 1000.0

            modal = UpdateDraftModal(cog1, 1234, 201, None, None, 90)
            modal.version._value = "🌙 Moonys v4.0"
            modal.notes._value = "• Nâng cấp DynamicItem cho /update"
            modal.impact._value = "Không gián đoạn dịch vụ"
            modal.when._value = ""

            submit_inter = MagicMock(spec=discord.Interaction)
            submit_inter.guild = guild
            submit_inter.guild_id = guild.id
            submit_inter.channel_id = 201
            submit_inter.user = MagicMock(spec=discord.Member, id=1234)
            submit_inter.response.defer = AsyncMock()
            submit_inter.followup.send = AsyncMock(return_value=MagicMock(spec=discord.Message, id=400))

            await modal.on_submit(submit_inter)

            preview: UpdatePreview = submit_inter.followup.send.await_args.kwargs["view"]
            self.assertIsInstance(preview, UpdatePreview)
            draft_id = preview.draft_id
            self.assertEqual(len(draft_id), 8)

            custom_ids = _collect_custom_ids(preview)
            self.assertEqual(
                set(custom_ids.keys()),
                {
                    f"upd:ch:{draft_id}",
                    f"upd:role:{draft_id}",
                    f"upd:run:{draft_id}",
                    f"upd:edit:{draft_id}",
                    f"upd:cancel:{draft_id}",
                },
            )

            saved = await bot1.db.get_update_draft(100, draft_id)
            self.assertIsNotNone(saved)
            assert saved is not None
            self.assertEqual(saved.owner_id, 1234)
            self.assertEqual(saved.version_title, "🌙 Moonys v4.0")
            self.assertEqual(saved.raw_changes, "• Nâng cấp DynamicItem cho /update")
            self.assertEqual(saved.notes, "Không gián đoạn dịch vụ")
            self.assertEqual(saved.duration_seconds, 90)
            self.assertEqual(saved.target_channel_id, 201)
            self.assertIsNone(saved.ping_role_id)
            self.assertEqual(saved.created_at, 1000.0)

        # Phase 2: Simulate full bot restart with Bot instance #2 on the same SQLite DB.
        bot2 = Moonys(self._make_settings())
        async with bot2:
            with patch.object(bot2.tree, "sync", AsyncMock(return_value=[])):
                await bot2.setup_hook()
            bot2.is_owner = AsyncMock(return_value=False)
            cog2 = bot2.cog(UpdateTracker)
            cog2.clock = lambda: 1050.0

            registered_classes = set(bot2._connection._view_store._dynamic_items.values())
            for expected_cls in (
                UpdateDraftChannelSelect,
                UpdateDraftRoleSelect,
                UpdateDraftRunButton,
                UpdateDraftEditButton,
                UpdateDraftCancelButton,
            ):
                self.assertIn(expected_cls, registered_classes)

            def make_inter(user_id: int = 1234, data: dict | None = None) -> MagicMock:
                inter = MagicMock(spec=discord.Interaction)
                inter.client = bot2
                inter.guild = guild
                inter.guild_id = guild.id
                inter.channel_id = 201
                inter.user = MagicMock(spec=discord.Member, id=user_id)
                inter.data = data or {}
                inter.response.is_done.return_value = False
                inter.response.defer = AsyncMock()
                inter.response.send_message = AsyncMock()
                inter.response.send_modal = AsyncMock()
                inter.followup.send = AsyncMock()
                inter.edit_original_response = AsyncMock()
                return inter

            # 1) Channel select DynamicItem (`upd:ch:{draft_id}`)
            ch_match = UpdateDraftChannelSelect.__discord_ui_compiled_template__.fullmatch(
                f"upd:ch:{draft_id}"
            )
            assert ch_match is not None
            ch_item = await UpdateDraftChannelSelect.from_custom_id(
                make_inter(), discord.ui.ChannelSelect(custom_id=f"upd:ch:{draft_id}"), ch_match
            )
            ch_inter = make_inter(data={"values": ["202"]})
            await ch_item.callback(ch_inter)
            ch_inter.response.defer.assert_awaited_once()
            reloaded = await bot2.db.get_update_draft(100, draft_id)
            assert reloaded is not None
            self.assertEqual(reloaded.target_channel_id, 202)

            # 2) Role select DynamicItem (`upd:role:{draft_id}`) - reject @everyone, accept role 305
            role_match = UpdateDraftRoleSelect.__discord_ui_compiled_template__.fullmatch(
                f"upd:role:{draft_id}"
            )
            assert role_match is not None
            role_item = await UpdateDraftRoleSelect.from_custom_id(
                make_inter(), discord.ui.RoleSelect(custom_id=f"upd:role:{draft_id}"), role_match
            )
            everyone_inter = make_inter(data={"values": ["100"]})
            await role_item.callback(everyone_inter)
            everyone_inter.response.send_message.assert_awaited_once()

            valid_role_inter = make_inter(data={"values": ["305"]})
            await role_item.callback(valid_role_inter)
            reloaded = await bot2.db.get_update_draft(100, draft_id)
            assert reloaded is not None
            self.assertEqual(reloaded.ping_role_id, 305)

            # 3) Edit button DynamicItem (`upd:edit:{draft_id}`) -> modal updates persisted draft
            edit_match = UpdateDraftEditButton.__discord_ui_compiled_template__.fullmatch(
                f"upd:edit:{draft_id}"
            )
            assert edit_match is not None
            edit_btn = await UpdateDraftEditButton.from_custom_id(
                make_inter(), discord.ui.Button(custom_id=f"upd:edit:{draft_id}", label="Sửa"), edit_match
            )
            edit_inter = make_inter()
            await edit_btn.callback(edit_inter)
            edit_modal: UpdateEditModal = edit_inter.response.send_modal.await_args.args[0]
            self.assertIsInstance(edit_modal, UpdateEditModal)
            edit_modal.heading._value = "🌙 Moonys v4.1 Chính thức"
            edit_modal.content._value = "Nội dung do Owner chỉnh sửa trực tiếp"
            modal_submit_inter = make_inter()
            await edit_modal.on_submit(modal_submit_inter)
            reloaded = await bot2.db.get_update_draft(100, draft_id)
            assert reloaded is not None
            self.assertEqual(reloaded.version_title, "🌙 Moonys v4.1 Chính thức")
            self.assertEqual(reloaded.manual_body, "Nội dung do Owner chỉnh sửa trực tiếp")

            # 4) Intruder cannot click `upd:run:{draft_id}`
            run_match = UpdateDraftRunButton.__discord_ui_compiled_template__.fullmatch(
                f"upd:run:{draft_id}"
            )
            assert run_match is not None
            run_btn = await UpdateDraftRunButton.from_custom_id(
                make_inter(), discord.ui.Button(custom_id=f"upd:run:{draft_id}", label="Run"), run_match
            )
            intruder_inter = make_inter(user_id=9999)
            await run_btn.callback(intruder_inter)
            intruder_inter.response.defer.assert_not_awaited()
            intruder_card = intruder_inter.response.send_message.await_args.kwargs["view"]
            self.assertIn(DRAFT_OWNER_DENIED, extract_v2_text(intruder_card))
            self.assertIsNotNone(await bot2.db.get_update_draft(100, draft_id))

            # 5) Owner clicks `upd:run:{draft_id}` -> defers immediately, posts to ch 202, deletes draft, disables controls
            call_order: list[str] = []
            owner_run_inter = make_inter(user_id=1234)
            owner_run_inter.response.defer = AsyncMock(
                side_effect=lambda *a, **kw: call_order.append("defer")
            )
            ch_target.send = AsyncMock(
                side_effect=lambda *a, **kw: (
                    call_order.append("send"),
                    MagicMock(
                        spec=discord.Message,
                        id=501,
                        jump_url="https://discord.com/channels/100/202/501",
                    ),
                )[1]
            )
            with patch.object(cog2, "start_task") as start_task:
                await run_btn.callback(owner_run_inter)

            self.assertEqual(call_order, ["defer", "send"])
            start_task.assert_called_once()
            self.assertIsNone(await bot2.db.get_update_draft(100, draft_id))

            disabled_view: UpdatePreview = owner_run_inter.edit_original_response.await_args.kwargs["view"]
            self.assertTrue(disabled_view.disabled)
            controls = _collect_custom_ids(disabled_view)
            self.assertEqual(len(controls), 5)
            for ctrl in controls.values():
                inner = ctrl.item if isinstance(ctrl, discord.ui.DynamicItem) else ctrl
                self.assertTrue(getattr(inner, "disabled", False))

            # 6) Re-clicking `upd:run:{draft_id}` after draft was published returns ephemeral Vietnamese notice
            stale_inter = make_inter(user_id=1234)
            await run_btn.callback(stale_inter)
            stale_inter.response.send_message.assert_awaited_once()
            self.assertTrue(stale_inter.response.send_message.await_args.kwargs["ephemeral"])
            stale_card = stale_inter.response.send_message.await_args.kwargs["view"]
            self.assertIn(DRAFT_GONE_MESSAGE, extract_v2_text(stale_card))

    async def test_fallback_channel_and_cancel_dynamic_button(self) -> None:
        guild, ch_initial, _ch_target, _sent_msg = self._mock_guild_and_channels()
        bot = Moonys(self._make_settings())
        async with bot:
            with patch.object(bot.tree, "sync", AsyncMock(return_value=[])):
                await bot.setup_hook()
            cog = bot.cog(UpdateTracker)

            # Draft with target_channel_id=None falls back to interaction.channel_id (201)
            draft_fallback = UpdateDraft(
                guild_id=100,
                id=int("aabbccdd", 16),
                draft_id="aabbccdd",
                owner_id=1234,
                version_title="Bản vá nhanh",
                raw_changes="Sửa lỗi kết nối",
                duration_seconds=45,
                target_channel_id=None,
                created_at=500.0,
            )
            await bot.db.create_update_draft(draft_fallback)

            inter = MagicMock(spec=discord.Interaction)
            inter.client = bot
            inter.guild = guild
            inter.guild_id = 100
            inter.channel_id = 201
            inter.user = MagicMock(spec=discord.Member, id=1234)
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock()
            inter.edit_original_response = AsyncMock()

            run_btn = UpdateDraftRunButton("aabbccdd")
            with patch.object(cog, "start_task"):
                await run_btn.callback(inter)
            ch_initial.send.assert_awaited_once()
            self.assertIsNone(await bot.db.get_update_draft(100, "aabbccdd"))

            # Draft cancelled via `upd:cancel:{draft_id}` deletes DB record and disables controls
            draft_cancel = UpdateDraft(
                guild_id=100,
                id=int("11223344", 16),
                draft_id="11223344",
                owner_id=1234,
                version_title="Nháp hủy",
                raw_changes="Thử nghiệm",
                duration_seconds=60,
                target_channel_id=201,
                created_at=600.0,
            )
            await bot.db.create_update_draft(draft_cancel)
            cancel_inter = MagicMock(spec=discord.Interaction)
            cancel_inter.client = bot
            cancel_inter.guild = guild
            cancel_inter.guild_id = 100
            cancel_inter.channel_id = 201
            cancel_inter.user = MagicMock(spec=discord.Member, id=1234)
            cancel_inter.response.is_done.return_value = False
            cancel_inter.response.defer = AsyncMock()
            cancel_inter.edit_original_response = AsyncMock()

            cancel_match = UpdateDraftCancelButton.__discord_ui_compiled_template__.fullmatch(
                "upd:cancel:11223344"
            )
            assert cancel_match is not None
            cancel_btn = await UpdateDraftCancelButton.from_custom_id(
                cancel_inter,
                discord.ui.Button(custom_id="upd:cancel:11223344", label="Hủy"),
                cancel_match,
            )
            await cancel_btn.callback(cancel_inter)
            cancel_inter.response.defer.assert_awaited_once()
            self.assertIsNone(await bot.db.get_update_draft(100, "11223344"))
            cancelled_view: UpdatePreview = cancel_inter.edit_original_response.await_args.kwargs["view"]
            self.assertTrue(cancelled_view.disabled)


if __name__ == "__main__":
    unittest.main()
