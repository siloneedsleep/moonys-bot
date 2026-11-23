from __future__ import annotations

import ast
import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.help import can_view_command, discover_commands
from bot.cogs.role_copy import RoleCopy, parse_guild_id
from bot.config import Settings
from bot.main import Moonys
from bot.services.role_copy import (
    RoleCopyProgress,
    build_role_copy_plan,
    build_role_positions,
    execute_role_copy,
)
from bot.ui.role_copy_v2 import RoleCopyPreview
from bot.utils.discord_io import Problem, RankDenied


def role(
    id: int,
    name: str,
    position: int,
    *,
    default: bool = False,
    managed: bool = False,
    tags: object = None,
    permissions: int = 0,
) -> MagicMock:
    result = MagicMock(spec=discord.Role)
    result.id = id
    result.name = name
    result.position = position
    result.is_default.return_value = default
    result.managed = managed
    result.tags = tags
    result.permissions = discord.Permissions(permissions)
    result.color = discord.Colour(0x1155AA)
    result.hoist = True
    result.mentionable = True
    result.unicode_emoji = None
    result.icon = None
    return result


class PlannerTests(unittest.TestCase):
    def test_system_and_all_tagged_roles_are_excluded(self) -> None:
        roles = [
            role(1, "@everyone", 0, default=True),
            role(2, "Managed", 1, managed=True),
            role(3, "Bot", 2, tags=SimpleNamespace(bot_id=40)),
            role(4, "Integration", 3, tags=SimpleNamespace(integration_id=50)),
            role(5, "Booster", 4, tags=SimpleNamespace(premium_subscriber=True)),
            role(
                6, "Subscription", 5, tags=SimpleNamespace(subscription_listing_id=60)
            ),
            role(7, "Human", 6),
        ]
        result = build_role_copy_plan(roles[::-1], [], discord.Permissions.all())
        self.assertEqual([item.name for item in result.to_create], ["Human"])
        self.assertEqual(result.skipped_system, tuple(item.name for item in roles[:-1]))

    def test_normalized_names_and_source_duplicates(self) -> None:
        source = [role(1, " Ｍember ", 1), role(2, "New", 2), role(3, " NEW ", 3)]
        target = [role(4, "ｍEMBER", 1)]
        result = build_role_copy_plan(source, target, discord.Permissions.all())
        self.assertEqual([item.name for item in result.to_create], ["New"])
        self.assertEqual(result.skipped_existing, (" Ｍember ", " NEW "))

    def test_capacity_limits_lowest_positions_first(self) -> None:
        source = [role(10, "Second", 2), role(11, "First", 1)]
        target = [role(100 + n, f"Role {n}", n) for n in range(249)]
        result = build_role_copy_plan(source, target, discord.Permissions.all())
        self.assertEqual(result.current_count + len(result.to_create), 250)
        self.assertEqual([item.name for item in result.to_create], ["First"])
        self.assertEqual(result.skipped_capacity, ("Second",))
        full = build_role_copy_plan(
            source, target + [role(501, "Full", 249)], discord.Permissions.all()
        )
        self.assertFalse(full.to_create)
        self.assertEqual(full.skipped_capacity, ("First", "Second"))

    def test_permission_mask_admin_and_cosmetic(self) -> None:
        original = discord.Permissions(manage_roles=True, send_messages=True)
        source = [role(10, "Member", 1, permissions=original.value)]
        limited = discord.Permissions(send_messages=True)
        clipped = build_role_copy_plan(source, [], limited)
        self.assertEqual(clipped.to_create[0].permissions, limited.value)
        self.assertEqual(clipped.trimmed_count, 1)
        admin = build_role_copy_plan(
            source, [], discord.Permissions(administrator=True)
        )
        self.assertEqual(admin.to_create[0].permissions, original.value)
        self.assertEqual(admin.trimmed_count, 0)
        cosmetic = build_role_copy_plan(source, [], limited, copy_permissions=False)
        self.assertEqual(cosmetic.to_create[0].permissions, 0)
        self.assertEqual(cosmetic.trimmed_count, 0)

    def test_reordering_uses_only_new_slots_below_bot(self) -> None:
        first = role(10, "First", 3)
        second = role(11, "Second", 1)
        existing = role(12, "Existing", 2)
        top = role(13, "Top", 4)
        current = [second, existing, first, top]
        self.assertEqual(
            build_role_positions([first, second], current, 4), {first: 1, second: 3}
        )
        self.assertEqual(build_role_positions([first, second], current, 3), {})

    def test_only_creation_and_relative_reordering_can_write(self) -> None:
        paths = [
            "bot/cogs/role_copy.py",
            "bot/services/role_copy.py",
            "bot/ui/role_copy_v2.py",
        ]
        for path in paths:
            tree = ast.parse(
                (Path(__file__).resolve().parents[1] / path).read_text(encoding="utf-8")
            )
            names = {
                node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
            }
            self.assertFalse(
                names
                & {
                    "delete",
                    "delete_roles",
                    "delete_channel",
                    "edit",
                    "add_roles",
                    "remove_roles",
                }
            )

    def test_guild_id_bounds(self) -> None:
        self.assertEqual(parse_guild_id(" 123 "), 123)
        for value in ("", "-1", "0", "１２", str(1 << 64), "9" * 5000):
            with self.subTest(value=value[:32]), self.assertRaises(Problem):
                parse_guild_id(value)


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.low = role(
            10, "Low", 1, permissions=discord.Permissions(send_messages=True).value
        )
        self.high = role(11, "High", 2)
        self.source = MagicMock(spec=discord.Guild, id=1, roles=[self.low, self.high])
        self.source.get_role.side_effect = {
            self.low.id: self.low,
            self.high.id: self.high,
        }.get
        self.existing = role(12, "Existing", 2)
        self.top = role(13, "Top", 4, managed=True)
        self.permissions = discord.Permissions(manage_roles=True)
        self.target = MagicMock(
            spec=discord.Guild, id=2, roles=[self.existing, self.top], features=[]
        )
        self.target.me = SimpleNamespace(
            guild_permissions=self.permissions, top_role=self.top
        )
        self.created_low = role(20, "Low", 3)
        self.created_high = role(21, "High", 1)
        self.target.fetch_roles = AsyncMock(
            return_value=[self.existing, self.top, self.created_high, self.created_low]
        )
        self.report = AsyncMock()
        self.abort = asyncio.Event()
        self.plan = build_role_copy_plan(
            self.source.roles, self.target.roles, self.permissions
        )
        self.run = RoleCopyProgress(len(self.plan.to_create))

    async def execute(self) -> None:
        with patch("bot.services.role_copy.asyncio.sleep", new=AsyncMock()):
            await execute_role_copy(
                self.source,
                self.target,
                self.plan,
                self.target.roles,
                self.run,
                self.abort,
                self.report,
                invoker_id=500,
                copy_icons=True,
                sync_hierarchy=True,
            )

    async def test_short_and_long_rate_limits(self) -> None:
        self.target.create_role.side_effect = [
            discord.RateLimited(0),
            self.created_low,
            discord.RateLimited(26),
        ]
        with patch(
            "bot.services.role_copy.asyncio.wait_for", side_effect=TimeoutError
        ) as wait:
            # Close the mock's coroutine argument when simulating the elapsed timer.
            async def timer(coro: Any, *, timeout: float) -> None:
                coro.close()
                raise TimeoutError

            wait.side_effect = timer
            await self.execute()
        self.assertEqual(self.run.status, "rate_limit")
        self.assertEqual(self.run.created, [self.created_low])
        self.assertEqual(self.run.total - self.run.processed, 1)
        self.assertEqual(self.target.create_role.await_count, 3)
        self.assertEqual(wait.call_args.kwargs["timeout"], 0.5)

    async def test_forbidden_does_not_prevent_next_role(self) -> None:
        err = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"),
            {"code": 50013, "message": "Missing permissions"},
        )
        self.target.create_role.side_effect = [err, self.created_high]
        await self.execute()
        self.assertEqual(self.run.created, [self.created_high])
        self.assertEqual(
            [(item.name, item.key) for item in self.run.failures],
            [("Low", "forbidden")],
        )
        self.assertEqual(
            self.target.create_role.await_args.kwargs["reason"],
            "Copy role từ 1 bởi 500",
        )

    async def test_applies_role_properties_and_positions_only_to_new_roles(
        self,
    ) -> None:
        self.target.create_role.side_effect = [self.created_low, self.created_high]
        await self.execute()
        args = self.target.create_role.await_args_list[0].kwargs
        self.assertEqual(args["name"], "Low")
        self.assertEqual(args["permissions"].value, 0)
        self.assertEqual(args["color"], self.low.color)
        self.assertTrue(args["hoist"] and args["mentionable"])
        self.assertEqual(
            self.target.edit_role_positions.await_args.kwargs["positions"],
            {self.created_low: 1, self.created_high: 3},
        )

    async def test_stop_keeps_roles_already_created(self) -> None:
        async def create(**kwargs: Any) -> discord.Role:
            self.abort.set()
            return self.created_low

        self.target.create_role.side_effect = create
        await self.execute()
        self.assertEqual(self.run.status, "stopped")
        self.assertEqual(self.run.created, [self.created_low])
        self.target.create_role.assert_awaited_once()

    async def test_drift_rechecks_target_duplicate(self) -> None:
        self.target.roles.append(role(15, " LOW ", 3))
        self.target.create_role.return_value = self.created_high
        await self.execute()
        self.assertEqual(self.run.skipped_existing, 1)
        self.target.create_role.assert_awaited_once()
        self.assertEqual(self.target.create_role.await_args.kwargs["name"], "High")


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_help_owner_gate_and_dry_run(self) -> None:
        bot = Moonys(
            Settings("offline", "m!", "", "test", Path(":memory:"), None, owner_id=3)
        )
        bot.owner_id = 3
        async with bot:
            await bot.add_cog(RoleCopy(bot))
            cog = bot.cog(RoleCopy)
            source = MagicMock(
                spec=discord.Guild,
                id=1,
                unavailable=False,
                roles=[role(25, "Member", 1)],
            )
            target = MagicMock(
                spec=discord.Guild, id=2, unavailable=False, roles=[], features=[]
            )
            target.me = SimpleNamespace(
                guild_permissions=discord.Permissions(manage_roles=True)
            )
            owner = MagicMock(spec=discord.Member, id=3, guild=target)
            other = MagicMock(spec=discord.Member, id=4, guild=target)
            info = discover_commands(bot)["copy_role"]
            self.assertEqual(info.badge, "[Owner BOT]")
            self.assertTrue(await can_view_command(bot, info, owner))
            self.assertFalse(await can_view_command(bot, info, other))
            self.assertIs(bot.get_command("cr"), cog.copy_role)
            ctx = MagicMock(
                spec=commands.Context, author=other, guild=target, interaction=None
            )
            ctx.send = AsyncMock()
            with self.assertRaises(RankDenied):
                await cog.show_preview(ctx, "1", None)
            ctx.author = owner
            with patch.object(bot, "get_guild", side_effect={1: source, 2: target}.get):
                await cog.show_preview(ctx, "1", None)
            panel = ctx.send.await_args.kwargs["view"]
            self.assertIsInstance(panel, RoleCopyPreview)
            self.assertEqual(panel.timeout, 300)
            self.assertFalse(panel.copy_icons)
            self.assertEqual(len(panel.plan.to_create), 1)
            target.create_role.assert_not_called()
            interaction = MagicMock(spec=discord.Interaction, user=other)
            with self.assertRaises(Problem):
                await panel.interaction_check(interaction)
