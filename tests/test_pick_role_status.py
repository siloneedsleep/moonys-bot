from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.database.models import PickRolePanel, QuarantineSnapshot
from bot.services.gemini_service import GeminiError
from bot.services.status_update import (
    detect_notification_role,
    generate_status,
    parse_announcement,
    role_text,
)
from bot.ui.pick_role_v2 import DANGEROUS, apply_roles, feedback, panel_view, safe_role
from bot.ui.status_update_v2 import announcement_card
from bot.utils.security_helpers import Locks


class StatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_parsing_placement_and_limits(self):
        draft = parse_announcement(json.dumps({"title": "T" * 400, "body": "intro\nmore", "ping_placement": "after_intro"}))
        self.assertLessEqual(len(draft.title), 200)
        self.assertEqual(role_text(draft, 123), "intro\n\n<@&123>\nmore")
        draft.body = "a {{NOTIFY_ROLE}} b {{NOTIFY_ROLE}}"
        self.assertEqual(role_text(draft, 123).count("<@&123>"), 1)
        self.assertNotIn("NOTIFY_ROLE", role_text(draft, None))
        self.assertEqual(parse_announcement("plain text").body, "plain text")
        self.assertLessEqual(len(parse_announcement("x" * 5000).body), 2700)

    async def test_detect_and_missing_key(self):
        role = MagicMock(name="role")
        role.name, role.managed = "Thông báo bot", False
        role.is_default.return_value = False
        self.assertIs(detect_notification_role([role]), role)
        with self.assertRaises(GeminiError) as error:
            await generate_status(None, "test", "notes")
        self.assertEqual(error.exception.key, "ask.missing")

    async def test_card_without_icons(self):
        guild = SimpleNamespace(icon=None, name="Moonys")
        bot = SimpleNamespace(user=None)
        view = announcement_card(parse_announcement("hello"), guild, bot, None)
        self.assertIsInstance(view, discord.ui.LayoutView)
        self.assertTrue(view.to_components())

    async def test_quota_and_timeout(self):
        for status, key in ((429, "ask.quota"), (403, "ask.credentials"), (404, "ask.model_unavailable")):
            response = AsyncMock()
            response.status = status
            session = MagicMock()
            session.post.return_value.__aenter__ = AsyncMock(return_value=response)
            session.post.return_value.__aexit__ = AsyncMock(return_value=None)
            session_cm = MagicMock()
            session_cm.__aenter__ = AsyncMock(return_value=session)
            session_cm.__aexit__ = AsyncMock(return_value=None)
            with patch("bot.services.status_update.aiohttp.ClientSession", return_value=session_cm), self.assertRaises(GeminiError) as error:
                await generate_status("key", "test", "notes")
            self.assertEqual(error.exception.key, key)
        with patch("bot.services.status_update.aiohttp.ClientSession", side_effect=TimeoutError), self.assertRaises(GeminiError) as error:
            await generate_status("key", "test", "notes")
        self.assertEqual(error.exception.key, "ask.timeout")


class RoleTests(unittest.IsolatedAsyncioTestCase):
    def role(self, role_id):
        role = MagicMock()
        role.id, role.guild, role.name = role_id, SimpleNamespace(id=1), f"Role {role_id}"
        role.managed, role.tags = False, None
        role.is_default.return_value = False
        role.permissions = SimpleNamespace(**dict.fromkeys(DANGEROUS, False))
        role.__lt__.return_value = True
        return role

    async def test_security_and_persistent_views(self):
        guild = MagicMock(id=1)
        guild.me.top_role = MagicMock()
        role = self.role(10)
        self.assertTrue(safe_role(role, guild))
        for permission in DANGEROUS:
            setattr(role.permissions, permission, True)
            self.assertFalse(safe_role(role, guild))
            setattr(role.permissions, permission, False)
        for field in ("managed", "tags"):
            setattr(role, field, True)
            self.assertFalse(safe_role(role, guild))
            setattr(role, field, False if field == "managed" else None)
        role.is_default.return_value = True
        self.assertFalse(safe_role(role, guild))
        role.is_default.return_value = False
        guild.get_role.return_value = role
        for style in ("buttons", "select"):
            panel = PickRolePanel(1, 2, ui_style=style, entries=[{"role_id": 10, "label": "Role"}])
            view = panel_view(panel, guild)
            self.assertIsNone(view.timeout)
            self.assertIn("pr_", str(view.to_components()))

    async def test_feedback_is_ephemeral_v2(self):
        interaction = MagicMock()
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()
        await feedback(interaction, "ok")
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertIsInstance(kwargs["view"], discord.ui.LayoutView)
        self.assertNotIn("embed", kwargs)

    async def test_selection_modes_and_quarantine(self):
        roles = {10: self.role(10), 11: self.role(11)}
        guild = MagicMock(spec=discord.Guild)
        guild.id = 1
        guild.me = MagicMock()
        guild.me.top_role = MagicMock()
        guild.get_role.side_effect = roles.get
        member = MagicMock(spec=discord.Member)
        member.id, member.roles, member.edit = 5, [roles[10]], AsyncMock()
        guild.fetch_member = AsyncMock(return_value=member)
        panel = PickRolePanel(1, 2, channel_id=3, message_id=4, entries=[{"role_id": 10}, {"role_id": 11}])
        db = MagicMock()
        db.find = AsyncMock(side_effect=lambda typ, *_: panel if typ is PickRolePanel else None)
        db.config = AsyncMock(return_value=SimpleNamespace(quarantine_role_id=0))
        bot = SimpleNamespace(db=db, locks=Locks())
        interaction = MagicMock()
        interaction.client, interaction.guild, interaction.user = bot, guild, member
        interaction.channel_id, interaction.message.id = 3, 4
        interaction.response.defer = AsyncMock()
        with patch("bot.ui.pick_role_v2.guild_lang", AsyncMock(return_value="vi")), patch("bot.ui.pick_role_v2.feedback", AsyncMock()):
            await apply_roles(interaction, 1, 2, [10], button=True)
            self.assertEqual(member.edit.await_args.kwargs["roles"], [])
            panel.selection_mode = "unique"
            await apply_roles(interaction, 1, 2, [11], button=True)
            self.assertEqual(member.edit.await_args.kwargs["roles"], [roles[11]])
            panel.selection_mode = "add_only"
            await apply_roles(interaction, 1, 2, [10], button=True)
            self.assertEqual(member.edit.await_count, 2)
            db.find.side_effect = lambda typ, *_: panel if typ is PickRolePanel else QuarantineSnapshot(1, 5)
            await apply_roles(interaction, 1, 2, [11], button=True)
            self.assertEqual(member.edit.await_count, 2)
