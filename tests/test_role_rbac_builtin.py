from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.config import (
    ALLOWED_GUILD_ID,
    ROLE_BQT_ID,
    ROLE_DEVELOPER_ID,
    ROLE_MANAGER_ID,
    ROLE_STAFF_ID,
    Settings,
)
from bot.database.models import GuildConfig, TicketConfig
from bot.main import Moonys
from bot.services.ticket_service import ticket_staff
from bot.utils.checks import (
    check_bot_admin,
    check_event_manager,
    is_owner_equivalent,
    staff,
)


def _member_with_roles(guild: discord.Guild, uid: int, role_ids: list[int]) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = uid
    member.guild = guild
    member.bot = False
    member.guild_permissions = discord.Permissions.none()
    member.roles = [SimpleNamespace(id=rid) for rid in role_ids]
    return member


class BuiltinRoleRbacTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test",
                Path(":memory:"),
                None,
                owner_id=9990001,
            )
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = ALLOWED_GUILD_ID
        self.guild.owner_id = 9990002

    async def test_builtin_role_hierarchy_matrix(self) -> None:
        cfg = GuildConfig(self.guild.id)
        t_cfg = TicketConfig(self.guild.id)

        bqt = _member_with_roles(self.guild, 1001, [ROLE_BQT_ID])
        dev = _member_with_roles(self.guild, 1002, [ROLE_DEVELOPER_ID])
        mgr = _member_with_roles(self.guild, 1003, [ROLE_MANAGER_ID])
        stf = _member_with_roles(self.guild, 1004, [ROLE_STAFF_ID])
        mem = _member_with_roles(self.guild, 1005, [123456])

        # BQT & Developer: Bot Admin + Event Manager + Staff + Ticket Staff, NOT Owner
        for actor in (bqt, dev):
            self.assertFalse(await is_owner_equivalent(self.bot, self.guild, actor))
            self.assertTrue(await check_bot_admin(self.bot, actor, self.guild))
            self.assertTrue(await check_event_manager(self.bot, self.guild, actor))
            self.assertTrue(staff(actor, cfg))
            self.assertTrue(await ticket_staff(self.bot, actor, t_cfg))

        # Manager: Event Manager + Staff + Ticket Staff, NOT Bot Admin or Owner
        self.assertFalse(await is_owner_equivalent(self.bot, self.guild, mgr))
        self.assertFalse(await check_bot_admin(self.bot, mgr, self.guild))
        self.assertTrue(await check_event_manager(self.bot, self.guild, mgr))
        self.assertTrue(staff(mgr, cfg))
        self.assertTrue(await ticket_staff(self.bot, mgr, t_cfg))

        # Staff: Staff + Ticket Staff, NOT Event Manager, Bot Admin, or Owner
        self.assertFalse(await is_owner_equivalent(self.bot, self.guild, stf))
        self.assertFalse(await check_bot_admin(self.bot, stf, self.guild))
        self.assertFalse(await check_event_manager(self.bot, self.guild, stf))
        self.assertTrue(staff(stf, cfg))
        self.assertTrue(await ticket_staff(self.bot, stf, t_cfg))

        # Regular member has none of these privileges
        self.assertFalse(await is_owner_equivalent(self.bot, self.guild, mem))
        self.assertFalse(await check_bot_admin(self.bot, mem, self.guild))
        self.assertFalse(await check_event_manager(self.bot, self.guild, mem))
        self.assertFalse(staff(mem, cfg))
        self.assertFalse(await ticket_staff(self.bot, mem, t_cfg))


if __name__ == "__main__":
    unittest.main()
