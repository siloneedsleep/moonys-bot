from __future__ import annotations

import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.antiscam import suspicious
from bot.config import Settings
from bot.database.models import Appeal, Case, GuildConfig, LockdownSnapshot
from bot.main import Moonys
from bot.services.lockdown import MASK, Lockdown, capture, changes
from bot.ui.setup_v2 import PAGES, SetupView
from bot.ui.views import IncidentButton, incident_view
from bot.utils.checks import Handled, command_guard
from bot.utils.discord_io import Problem
from bot.utils.security_helpers import stripped


def block(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        content=content,
        attachments=[],
        embeds=[],
        components=[],
        mention_everyone=False,
        message_snapshots=[],
    )


def user_data(key: int) -> dict[str, str | bool | None]:
    return {
        "id": str(key),
        "username": f"user{key}",
        "discriminator": "0",
        "avatar": None,
        "bot": key == 500,
    }


class DiscordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(Settings("offline", "!", "", "test", Path(":memory:"), None))
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock()) as sync:
            await self.bot.setup_hook()
            sync.assert_awaited_once_with(guild=None)
        self.bot._connection.user = discord.ClientUser(
            state=self.bot._connection, data=user_data(500)
        )
        assignments = {500: [109], 41: [102], 42: [102], 99: [101]}
        self.guild = discord.Guild(
            state=self.bot._connection,
            data={
                "id": "100",
                "name": "Offline",
                "owner_id": "99",
                "member_count": len(assignments),
                "members": [
                    {"user": user_data(key), "roles": roles, "flags": 0}
                    for key, roles in assignments.items()
                ],
                "roles": [
                    {
                        "id": "100",
                        "name": "@everyone",
                        "permissions": str(
                            discord.Permissions(
                                view_channel=True, send_messages=True
                            ).value
                        ),
                    },
                    {"id": "101", "position": 6, "name": "Staff", "permissions": "0"},
                    {
                        "id": "102",
                        "position": 1,
                        "name": "Ordinary",
                        "permissions": "0",
                    },
                    {
                        "id": "103",
                        "position": 2,
                        "name": "Quarantine",
                        "permissions": "0",
                    },
                    {"id": "109", "position": 8, "name": "Moonys", "permissions": "0"},
                ],
                "channels": [
                    {
                        "id": "201",
                        "type": 0,
                        "name": "general",
                        "position": 0,
                        "permission_overwrites": [],
                    }
                ],
            },
        )

    async def test_command_inventory_and_setup_payloads(self) -> None:
        self.assertEqual(len(self.bot.cogs), 6)
        self.assertEqual(len(self.bot.tree.get_commands()), 17)
        panel = self.bot.tree.get_command("setup")
        self.assertIsNone(self.bot.get_command("setup"))
        self.assertEqual(
            panel.default_permissions, discord.Permissions(administrator=True)
        )
        for name in (
            "bal",
            "daily",
            "work",
            "hunt",
            "shop",
            "buy",
            "rob",
            "coinflip",
            "leaderboard",
            "marry",
            "love",
            "couple-bank",
            "home",
            "divorce",
        ):
            category = (
                "MARRIAGE"
                if name in {"marry", "love", "couple-bank", "home", "divorce"}
                else "ECONOMY"
            )
            self.assertEqual(self.bot.get_command(name).extras["category"], category)
            self.assertEqual(
                self.bot.tree.get_command(name).extras["category"], category
            )
        for index in range(len(PAGES)):
            view = SetupView(self.bot, 1, GuildConfig(1), index)
            self.assertLessEqual(view.total_children_count, 40)
            self.assertEqual(
                view.to_components()[0]["type"], discord.ComponentType.container.value
            )
        self.assertTrue(incident_view(100, 10, 4321, "unlock", "logs").is_persistent())

    async def test_restrictions_prefix_and_slash(self) -> None:
        guild, channel = self.guild, self.guild.get_channel(201)
        member = MagicMock(spec=discord.Member)
        member.guild = guild
        member.guild_permissions = discord.Permissions.none()
        ctx = MagicMock(spec=commands.Context)
        ctx.guild, ctx.author, ctx.bot, ctx.channel = guild, member, self.bot, channel
        ctx.command, ctx.message, ctx.send = (
            self.bot.get_command("daily"),
            AsyncMock(),
            AsyncMock(),
        )
        await self.bot.db.configure(guild.id, mode="WHITELIST", channels=[])
        for slash in (False, True):
            ctx.interaction = MagicMock() if slash else None
            with self.assertRaises(Handled):
                await command_guard(ctx)
            args = ctx.send.await_args.kwargs
            self.assertIsInstance(args["embed"], discord.Embed)
            if slash:
                self.assertTrue(args["ephemeral"])
                self.assertNotIn("delete_after", args)
            else:
                self.assertEqual(args["delete_after"], 5)
        ctx.message.delete.assert_awaited_once()
        member.guild_permissions = discord.Permissions(administrator=True)
        self.assertTrue(await command_guard(ctx))
        await self.bot.db.configure(guild.id, economy=False)
        with self.assertRaises(Handled):
            await command_guard(ctx)

    async def test_forwarded_scam_detection(self) -> None:
        outer, forwarded = block(""), block("MRBEAST")
        outer.message_snapshots = [forwarded]
        self.assertTrue(suspicious(outer))
        forwarded.content = "hello"
        self.assertFalse(suspicious(outer))
        forwarded.attachments.append(object())
        self.assertTrue(suspicious(outer))
        forwarded.attachments.clear()
        forwarded.embeds.append(discord.Embed(url="https://example.org"))
        self.assertTrue(suspicious(outer))

    async def test_honeypot_moderation_and_appeal_binding(self) -> None:
        guild = self.guild
        await self.bot.db.configure(guild.id, trap=201, trap_warning=444)
        cog = self.bot.get_cog("Antiscam")
        msg = block("hello")
        msg.guild, msg.author, msg.channel = (
            guild,
            guild.get_member(41),
            guild.get_channel(201),
        )
        msg.webhook_id, msg.id, msg.delete = None, 123, AsyncMock()
        with (
            patch.object(discord.Member, "timeout", AsyncMock()) as timeout,
            patch.object(discord.Member, "send", AsyncMock()) as dm,
            patch.object(discord.Guild, "ban", AsyncMock()) as ban,
        ):
            await cog.on_message(msg)
            timeout.assert_awaited_once()
            self.assertTrue(dm.await_args.kwargs["view"].is_persistent())
            appeal = await self.bot.db.find(Appeal, guild.id, msg.author.id)
            self.assertEqual(appeal.incident, msg.id)
            msg.message_snapshots = [block("@here gift")]
            await cog.on_message(msg)
            self.assertEqual(ban.await_args.kwargs["delete_message_seconds"], 86400)
            self.assertEqual(msg.delete.await_count, 2)
            btn = IncidentButton("appeal", guild.id, msg.author.id, msg.id)
            with self.assertRaises(Problem):
                await cog.pending(
                    guild, SimpleNamespace(user=guild.get_member(42)), btn
                )

    async def test_quarantine_invites_and_staff_resolution(self) -> None:
        guild, cog = self.guild, self.bot.get_cog("Quarantine")
        member, moderator = guild.get_member(41), guild.get_member(99)
        await self.bot.db.configure(
            guild.id, room=201, quarantine_role=103, staff_roles=[101]
        )
        thread = MagicMock(spec=discord.Thread)
        thread.id, thread.mention = 601, "<#601>"
        thread.add_user, thread.remove_user, thread.edit = (
            AsyncMock(),
            AsyncMock(),
            AsyncMock(),
        )
        thread.send = AsyncMock(return_value=SimpleNamespace(id=602))
        interaction = MagicMock(spec=discord.Interaction)
        interaction.response.is_done.return_value = True
        interaction.followup.send = AsyncMock()
        interaction.channel_id = thread.id
        with (
            patch.object(discord.TextChannel, "edit", AsyncMock()) as room_edit,
            patch.object(
                discord.TextChannel, "create_thread", AsyncMock(return_value=thread)
            ) as create,
            patch.object(discord.Member, "edit", AsyncMock()) as edit,
            patch.object(
                discord.Guild, "fetch_channel", AsyncMock(return_value=thread)
            ),
            patch.object(discord.Guild, "fetch_member", AsyncMock(return_value=member)),
        ):
            await cog.open_case(member, "Review")
            room_overwrite = room_edit.await_args.kwargs["overwrites"][
                guild.get_role(103)
            ]
            self.assertTrue(room_overwrite.view_channel)
            self.assertFalse(room_overwrite.send_messages)
            self.assertTrue(room_overwrite.send_messages_in_threads)
            self.assertEqual(
                create.await_args.kwargs["type"], discord.ChannelType.private_thread
            )
            self.assertFalse(create.await_args.kwargs["invitable"])
            self.assertEqual(
                {call.args[0].id for call in thread.add_user.await_args_list}, {41, 99}
            )
            self.assertEqual([r.id for r in edit.await_args.kwargs["roles"]], [103])
            self.assertEqual(
                (await self.bot.db.find(Case, guild.id, member.id)).roles, [102]
            )
            btn = IncidentButton("restore", guild.id, member.id, thread.id)
            interaction.user = member
            with self.assertRaises(Problem):
                await cog.handle_button(interaction, guild, btn)
            interaction.user = moderator
            await cog.handle_button(interaction, guild, btn)
            self.assertEqual([r.id for r in edit.await_args.kwargs["roles"]], [102])
            thread.remove_user.assert_awaited_once()
            self.assertTrue(thread.edit.await_args.kwargs["locked"])
            self.assertTrue(thread.edit.await_args.kwargs["archived"])
            self.assertIsNone(await self.bot.db.find(Case, guild.id, member.id))

    async def test_panic_closed_dm_falls_back_to_targeted_staff_ping(self) -> None:
        cog = self.bot.get_cog("Security")
        error = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "Closed DMs"
        )
        with (
            patch.object(discord.Member, "send", AsyncMock(side_effect=error)) as dm,
            patch.object(discord.TextChannel, "send", AsyncMock()) as alert,
        ):
            await cog.alert_admins(
                self.guild,
                GuildConfig(self.guild.id, alerts=201),
                LockdownSnapshot(self.guild.id, incident=12),
                "Lockdown active.",
            )
            dm.assert_awaited_once()
            self.assertEqual(alert.await_args.args[0], self.guild.owner.mention)
            self.assertEqual(
                alert.await_args.kwargs["allowed_mentions"].users, [self.guild.owner]
            )

    async def test_raid_velocity_crossing_and_anti_nuke_attribution(self) -> None:
        guild = self.guild
        security = self.bot.get_cog("Security")
        await self.bot.db.configure(guild.id, join_limit=1, nuke_limit=1)
        with patch.object(security, "panic_change", AsyncMock()) as panic:
            await security.on_member_join(guild.get_member(41))
            await security.on_member_join(guild.get_member(42))
            panic.assert_awaited_once()
            self.assertTrue(panic.await_args.kwargs["automatic"])

        entry = SimpleNamespace(id=1, target=discord.Object(201), user_id=41)

        async def entries(
            guild: discord.Guild, **kwargs: object
        ) -> AsyncIterator[SimpleNamespace]:
            yield entry

        with (
            patch.object(discord.Guild, "audit_logs", entries),
            patch.object(discord.Member, "edit", AsyncMock()) as edit,
            patch.object(discord.Member, "send", AsyncMock()) as dm,
        ):
            await security.audit(guild, discord.AuditLogAction.channel_delete, 201)
            await security.audit(guild, discord.AuditLogAction.channel_delete, 201)
            edit.assert_not_awaited()
            entry.id = 2
            await security.audit(guild, discord.AuditLogAction.role_delete, 201)
            self.assertEqual(edit.await_args.kwargs["roles"], [])
            dm.assert_awaited_once()
            await self.bot.db.configure(guild.id, trusted_roles=[102])
            entry.id = 3
            await security.audit(guild, discord.AuditLogAction.ban, 201)
            self.assertEqual(edit.await_count, 1)

    async def test_heal_deleted_honeypot_and_warning(self) -> None:
        guild, channel = self.guild, self.guild.get_channel(201)
        await self.bot.db.configure(
            guild.id, trap=999, trap_warning=1000, staff_roles=[101]
        )
        cog = self.bot.get_cog("Antiscam")
        missing = discord.NotFound(
            SimpleNamespace(status=404, reason="Gone"), "Missing"
        )
        with (
            patch.object(
                discord.Guild, "fetch_channel", AsyncMock(side_effect=missing)
            ),
            patch.object(
                discord.Guild, "create_text_channel", AsyncMock(return_value=channel)
            ) as create,
            patch.object(discord.TextChannel, "move", AsyncMock()),
            patch.object(discord.TextChannel, "edit", AsyncMock()) as edit,
            patch.object(
                discord.TextChannel, "fetch_message", AsyncMock(side_effect=missing)
            ),
            patch.object(
                discord.TextChannel,
                "send",
                AsyncMock(
                    side_effect=[SimpleNamespace(id=2001), SimpleNamespace(id=2002)]
                ),
            ) as send,
            patch.object(self.bot, "get_guild", return_value=guild),
        ):
            await cog.on_guild_channel_delete(SimpleNamespace(id=999, guild=guild))
            create.assert_awaited_once()
            updated = await self.bot.db.config(guild.id)
            self.assertEqual((updated.trap, updated.trap_warning), (201, 2001))
            overrides = edit.await_args.kwargs["overwrites"]
            self.assertTrue(overrides[guild.default_role].send_messages)
            self.assertFalse(overrides[guild.get_role(101)].send_messages)
            await cog.warning_deleted(guild.id, 201, {2001})
            self.assertEqual((await self.bot.db.config(guild.id)).trap_warning, 2002)
            self.assertEqual(send.await_count, 2)

    async def test_permission_round_trip(self) -> None:
        guild = self.guild
        role = guild.get_role(101)
        original = discord.PermissionOverwrite(
            send_messages=True, add_reactions=False, embed_links=True
        )
        allow, deny = original.pair()
        payload = {
            "id": "202",
            "type": 0,
            "name": "chat",
            "position": 0,
            "permission_overwrites": [
                {
                    "id": "101",
                    "type": 0,
                    "allow": str(allow.value),
                    "deny": str(deny.value),
                },
            ],
        }
        channel = discord.TextChannel(
            state=self.bot._connection, guild=guild, data=payload
        )
        state = capture(channel)
        locked = changes(channel, state, True)
        self.assertFalse(locked[guild.default_role].send_messages)
        self.assertIsNone(locked[role].send_messages)
        self.assertTrue(locked[role].embed_links)
        self.assertFalse(stripped(guild.default_role.permissions).value & MASK)
        with patch.object(
            discord.TextChannel, "overwrites", property(lambda _: locked.copy())
        ):
            restored = changes(channel, state, False)
        self.assertEqual(restored, {role: original})

    async def test_panic_partial_failure_preserves_original_across_retry(self) -> None:
        lock = Lockdown(self.bot)
        guild = self.guild
        original = guild.default_role.permissions.value
        patches = [
            patch.object(
                discord.Guild, "fetch_channels", AsyncMock(return_value=guild.channels)
            ),
            patch.object(
                discord.Guild, "fetch_roles", AsyncMock(return_value=guild.roles)
            ),
            patch.object(
                self.bot,
                "fetch_guild",
                AsyncMock(
                    return_value=SimpleNamespace(
                        verification_level=discord.VerificationLevel.low
                    )
                ),
            ),
            patch.object(discord.Guild, "edit", AsyncMock()),
            patch.object(discord.Role, "edit", AsyncMock()),
            patch.object(
                lock,
                "channel",
                AsyncMock(side_effect=[Problem("channel unavailable"), None, None]),
            ),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        snap, result = await lock.apply(guild, True, "raid", 123)
        self.assertIn("pending", result)
        self.assertEqual(snap.phase, "locking")
        await lock.apply(guild, True, "retry", 456)
        saved = await self.bot.db.find(LockdownSnapshot, guild.id)
        self.assertEqual(
            (saved.incident, saved.permissions, saved.verification), (123, original, 1)
        )
        with self.assertRaises(Problem):
            await lock.apply(guild, False, "stale control", 123, expected=789)
        await lock.apply(guild, False, "unlock", 123, expected=123)
        self.assertIsNone(await self.bot.db.find(LockdownSnapshot, guild.id))
        self.assertEqual(
            discord.Role.edit.await_args.kwargs["permissions"].value, original
        )
        self.assertEqual(
            discord.Guild.edit.await_args.kwargs["verification_level"],
            discord.VerificationLevel.low,
        )
