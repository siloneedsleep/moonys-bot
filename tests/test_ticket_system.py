from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.config import Settings
from bot.database.adapter import open_repository
from bot.database.models import TicketCategoryItem, TicketConfig, TicketRecord
from bot.main import Moonys
from bot.services.ticket_service import transition_ticket, validate_creation
from bot.ui.ticket_v2 import (
    TicketButton,
    TicketCreateModal,
    TicketOpenSelect,
    TicketRateButton,
    ticket_panel_view,
)
from bot.ui.v2_factory import extract_v2_text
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


class TicketCogAndV2FlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(
            Settings("offline", "m!", "", "test", Path(":memory:"), None, owner_id=1234)
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(return_value=False)
        self.cog = self.bot.get_cog("Ticket")

        self.guild = MagicMock(spec=discord.Guild, id=100, owner_id=909)
        self.guild.name = "Moonys Support"
        self.guild.icon = None
        self.guild.default_role = MagicMock(spec=discord.Role, id=100)
        self.guild.me = MagicMock(spec=discord.Member, id=500, bot=True)

        self.staff_role = MagicMock(spec=discord.Role, id=301)
        self.category_ch = MagicMock(spec=discord.CategoryChannel, id=401)
        self.log_ch = MagicMock(spec=discord.TextChannel, id=402)
        self.log_ch.send = AsyncMock(return_value=MagicMock(spec=discord.Message, id=8001))
        self.panel_ch = MagicMock(spec=discord.TextChannel, id=403)
        self.panel_ch.send = AsyncMock(
            return_value=MagicMock(
                spec=discord.Message,
                id=8002,
                jump_url="https://discord.com/channels/100/403/8002",
            )
        )

        self.opener = MagicMock(spec=discord.Member, id=41, bot=False, mention="<@41>", display_name="Opener", roles=[])
        self.opener.guild = self.guild
        self.opener.guild_permissions = discord.Permissions.none()
        self.opener.send = AsyncMock()

        self.staff_member = MagicMock(spec=discord.Member, id=42, bot=False, mention="<@42>", display_name="Staff", roles=[self.staff_role])
        self.staff_member.guild = self.guild
        self.staff_member.guild_permissions = discord.Permissions.none()

        self.guest = MagicMock(spec=discord.Member, id=43, bot=False, mention="<@43>", display_name="Guest", roles=[])
        self.guest.guild = self.guild
        self.guest.guild_permissions = discord.Permissions.none()

        self.ticket_channel = MagicMock(spec=discord.TextChannel, id=501, mention="<#501>")
        self.ticket_channel.guild = self.guild
        self.ctrl_msg = MagicMock(spec=discord.Message, id=6001)
        self.ctrl_msg.edit = AsyncMock()
        self.ticket_channel.send = AsyncMock(return_value=self.ctrl_msg)
        self.ticket_channel.fetch_message = AsyncMock(return_value=self.ctrl_msg)
        self.ticket_channel.set_permissions = AsyncMock()
        self.ticket_channel.delete = AsyncMock()

        msg = SimpleNamespace(
            author=self.opener,
            created_at=datetime(2026, 2, 1, tzinfo=UTC),
            clean_content="<script>alert(1)</script> cần hỗ trợ",
            embeds=[],
            attachments=[],
            components=[],
        )

        async def history(**kwargs):
            yield msg

        self.ticket_channel.history = history
        self.guild.create_text_channel = AsyncMock(return_value=self.ticket_channel)
        self.guild.get_role.side_effect = lambda rid: self.staff_role if rid == 301 else None
        self.guild.get_channel.side_effect = lambda cid: {
            401: self.category_ch,
            402: self.log_ch,
            403: self.panel_ch,
            501: self.ticket_channel,
        }.get(cid)
        self.guild.get_member.side_effect = lambda uid: {
            41: self.opener,
            42: self.staff_member,
            43: self.guest,
        }.get(uid)

    def _inter(self, user: discord.abc.User, *, guild: discord.Guild | None = None) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild = guild
        inter.channel = self.ticket_channel if guild else None
        inter.user = user
        inter.response.is_done.return_value = False
        inter.response.defer = AsyncMock()
        inter.response.send_message = AsyncMock()
        inter.response.edit_message = AsyncMock()
        inter.response.send_modal = AsyncMock()
        inter.edit_original_response = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    async def test_ticket_commands_dynamic_items_lifecycle_and_dm_rating(self) -> None:
        cmd = self.bot.get_command("ticket")
        self.assertIsNotNone(cmd)
        for alias in ("tk", "hotro"):
            self.assertIs(self.bot.get_command(alias), cmd)
        slash_group = self.bot.tree.get_command("ticket")
        self.assertEqual(
            {sub.name for sub in slash_group.commands},
            {"setup", "panel", "claim", "close", "add", "remove", "stats"},
        )

        cfg = TicketConfig(
            self.guild.id,
            category_id=401,
            log_channel_id=402,
            staff_role_ids=[301],
        )
        await self.bot.db.upsert_ticket_config(cfg)

        # Panel V2 uses persistent TicketOpenSelect DynamicItem
        panel_ctx = MagicMock(spec=commands.Context)
        panel_ctx.bot, panel_ctx.guild, panel_ctx.channel = self.bot, self.guild, self.panel_ch
        panel_ctx.author = MagicMock(spec=discord.Member, id=909, guild=self.guild)
        panel_ctx.interaction = None
        panel_ctx.send = AsyncMock()
        await self.cog.panel_command.callback(self.cog, panel_ctx, self.panel_ch)
        panel_view = self.panel_ch.send.await_args.kwargs["view"]
        self.assertIsNone(panel_view.timeout)
        self.assertTrue(TicketOpenSelect.__discord_ui_compiled_template__.fullmatch(f"tkt_sel:{self.guild.id}"))

        # Opening category shows TicketCreateModal -> submit creates private channel + TicketRecord
        sel_inter = self._inter(self.opener, guild=self.guild)
        await self.cog.open_category_modal(sel_inter, self.guild.id, "support")
        modal = sel_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, TicketCreateModal)
        submit_inter = self._inter(self.opener, guild=self.guild)
        await self.cog.create_ticket_from_modal(
            submit_inter, "support", "Cần hỗ trợ tài khoản", "Chi tiết lỗi phát sinh trong kênh."
        )
        record = await self.bot.db.get_ticket_by_channel(self.guild.id, 501)
        self.assertIsNotNone(record)
        self.assertEqual((record.ticket_number, record.status), (1, "open"))
        ctrl_view = self.ticket_channel.send.await_args.kwargs["view"]
        self.assertIn(f"tkt_claim:{record.ticket_id}", str(ctrl_view.to_components()))

        # Staff add & remove member + claim
        ctx_staff = MagicMock(spec=commands.Context)
        ctx_staff.bot, ctx_staff.guild, ctx_staff.channel = self.bot, self.guild, self.ticket_channel
        ctx_staff.author = self.staff_member
        ctx_staff.interaction = None
        ctx_staff.send = AsyncMock()
        await self.cog.add_command.callback(self.cog, ctx_staff, self.guest)
        self.assertIn(43, (await self.bot.db.get_ticket_by_id(self.guild.id, record.ticket_id)).added_user_ids)
        await self.cog.remove_command.callback(self.cog, ctx_staff, self.guest)
        self.assertNotIn(43, (await self.bot.db.get_ticket_by_id(self.guild.id, record.ticket_id)).added_user_ids)
        await self.cog.claim_command.callback(self.cog, ctx_staff)
        self.assertEqual((await self.bot.db.get_ticket_by_id(self.guild.id, record.ticket_id)).claimed_by_id, 42)

        # 2-step close button -> confirm closes ticket, uploads XSS-escaped HTML transcript & DMs 5-star buttons
        close_inter = self._inter(self.opener, guild=self.guild)
        await self.cog.handle_button(close_inter, "close", record.ticket_id)
        confirm_view = close_inter.response.send_message.await_args.kwargs["view"]
        self.assertIn(f"tkt_confirm:{record.ticket_id}", str(confirm_view.to_components()))

        confirm_inter = self._inter(self.opener, guild=self.guild)
        await self.cog.handle_button(confirm_inter, "confirm", record.ticket_id)
        closed = await self.bot.db.get_ticket_by_id(self.guild.id, record.ticket_id)
        self.assertEqual((closed.status, closed.transcript_saved), ("closed", True))
        self.log_ch.send.assert_awaited_once()
        log_file = self.log_ch.send.await_args.kwargs["file"]
        self.assertTrue(log_file.filename.endswith(".html"))
        self.opener.send.assert_awaited_once()
        dm_view = self.opener.send.await_args.kwargs["view"]
        self.assertIn(f"tkt_rate:{self.guild.id}:{record.ticket_id}:5", str(dm_view.to_components()))

        # Persistent DynamicItem reconstruction for DM rating with guild=None
        rate_match = TicketRateButton.__discord_ui_compiled_template__.fullmatch(
            f"tkt_rate:{self.guild.id}:{record.ticket_id}:5"
        )
        self.assertIsNotNone(rate_match)
        dm_inter = self._inter(self.opener, guild=None)
        rate_item = await TicketRateButton.from_custom_id(dm_inter, MagicMock(), rate_match)
        await rate_item.callback(dm_inter)
        self.assertEqual((await self.bot.db.get_ticket_by_id(self.guild.id, record.ticket_id)).rating, 5)
        self.assertIn("5/5", extract_v2_text(dm_inter.response.edit_message.await_args.kwargs["view"]))

        # Staff stats, reopen & delete
        await self.cog.stats_command.callback(self.cog, ctx_staff)
        self.assertIn("5.00⭐", extract_v2_text(ctx_staff.send.await_args.kwargs["view"]))
        await self.cog.handle_button(self._inter(self.staff_member, guild=self.guild), "reopen", record.ticket_id)
        self.assertEqual((await self.bot.db.get_ticket_by_id(self.guild.id, record.ticket_id)).status, "open")
        await self.cog.close_command.callback(self.cog, ctx_staff, reason="Xong")
        del_match = TicketButton.__discord_ui_compiled_template__.fullmatch(f"tkt_delete:{record.ticket_id}")
        self.assertIsNotNone(del_match)
        await self.cog.handle_button(self._inter(self.staff_member, guild=self.guild), "delete", record.ticket_id)
        self.ticket_channel.delete.assert_awaited_once()
        self.assertEqual((await self.bot.db.get_ticket_by_id(self.guild.id, record.ticket_id)).status, "deleted")

        # Also validate TicketPanelView button style renders cleanly
        cfg.panel_ui_style = "buttons"
        btn_panel = ticket_panel_view(cfg, self.guild)
        self.assertIn("tkt_cat:support", str(btn_panel.to_components()))
