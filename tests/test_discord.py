from __future__ import annotations

import unittest
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.antiscam import (
    TRAP_CHANNEL_NAME,
    normalize_text,
    server_scam_reason,
    suspicious,
)
from bot.cogs.giveaway import parse_duration, pick_weighted_winners
from bot.config import Settings
from bot.database.models import (
    Appeal,
    Case,
    GiveawayData,
    GuildConfig,
    LockdownSnapshot,
    UserEconomy,
)
from bot.main import Moonys
from bot.services.lockdown import MASK, Lockdown, capture, changes
from bot.ui.setup_v2 import PAGES, SetupView
from bot.ui.views import (
    GiveawayJoinButton,
    IncidentButton,
    giveaway_view,
    incident_view,
)
from bot.utils.checks import Handled, command_guard
from bot.utils.discord_io import Problem
from bot.utils.security_helpers import JoinTracker, assess_member_threat, stripped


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
        self.assertEqual(len(self.bot.cogs), 7)
        self.assertEqual(len(self.bot.tree.get_commands()), 21)
        panel = self.bot.tree.get_command("setup")
        self.assertIsNone(self.bot.get_command("setup"))
        self.assertEqual(
            panel.default_permissions, discord.Permissions(administrator=True)
        )
        for name in ("gcreate", "gend", "greroll", "glist"):
            self.assertIsNotNone(self.bot.get_command(name))
            self.assertIsNotNone(self.bot.tree.get_command(name))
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
        gview = giveaway_view(100, 8888)
        self.assertTrue(gview.is_persistent())
        self.assertEqual(gview.children[0].item.label, "🎉 Tham gia")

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

    async def test_botguard_slow_drip_batch_and_threat_scoring(self) -> None:
        now_dt = discord.utils.utcnow()
        config = GuildConfig(self.guild.id, join_limit=2, join_window=15, age_days=7)
        tracker = JoinTracker()

        def fake_member(
            uid: int,
            name: str,
            age_hours: float,
            *,
            avatar: object | None = None,
            flags_val: int = 0,
        ) -> MagicMock:
            m = MagicMock(spec=discord.Member)
            m.id = uid
            m.name = name
            m.display_name = name
            m.mention = f"<@{uid}>"
            m.bot = False
            m.guild = self.guild
            m.avatar = avatar
            m.created_at = now_dt - timedelta(hours=age_hours)
            m.public_flags = discord.PublicUserFlags._from_value(flags_val)
            m.roles = [self.guild.default_role, self.guild.get_role(102)]
            m.top_role = self.guild.get_role(102)
            m.guild_permissions = discord.Permissions.none()
            return m

        # Slow-drip: 9 joins spaced 16s apart (never >= 3 in 15s, but >= 3*3=9 in 150s)
        t = 1000.0
        for i in range(9):
            m = fake_member(5000 + i, f"normal{i}_xyz", age_hours=24 * 60, avatar="img")
            burst, slow, _ = tracker.record(
                self.guild.id, m, burst_window=15, slow_window=150, now=t
            )
            self.assertLess(burst, 3)
            t += 16.0
        self.assertEqual(slow, 9)

        # Coordinated batch: sequential prefixes + batch creation timestamps + default avatars
        batch_tracker = JoinTracker()
        for i in range(4):
            raider = fake_member(6000 + i, f"raider_00{i}", age_hours=2)
            burst, slow, batch = batch_tracker.record(
                self.guild.id, raider, burst_window=15, slow_window=150, now=2000.0 + i
            )
        self.assertTrue(batch.coordinated)
        self.assertGreaterEqual(batch.prefix_cluster, 4)
        self.assertGreaterEqual(batch.creation_cluster, 4)
        self.assertTrue(batch.default_avatar_wave)

        # Threat scoring thresholds: safe (<65), quarantine (65-89), auto-ban (>=90)
        safe = fake_member(
            7001, "legit_user", age_hours=24 * 200, avatar="pic", flags_val=1 << 6
        )
        self.assertLess(assess_member_threat(safe, config).score, 65)

        suspect = fake_member(7002, "fresh_user", age_hours=12, avatar=None)
        suspect_score = assess_member_threat(suspect, config).score
        self.assertGreaterEqual(suspect_score, 65)
        self.assertLess(suspect_score, 90)

        critical = fake_member(7003, "raider_009", age_hours=2, avatar=None)
        critical_score = assess_member_threat(
            critical, config, burst_count=3, slow_count=4, batch=batch
        ).score
        self.assertGreaterEqual(critical_score, 90)

        security = self.bot.get_cog("Security")
        quarantine = self.bot.get_cog("Quarantine")
        await self.bot.db.configure(
            self.guild.id,
            join_limit=10,
            join_window=15,
            age_days=7,
            room=201,
            quarantine_role=103,
        )
        with (
            patch.object(quarantine, "open_case", AsyncMock()) as open_case,
            patch.object(discord.Guild, "ban", AsyncMock()) as ban,
        ):
            await security.on_member_join(suspect)
            open_case.assert_awaited_once()
            ban.assert_not_awaited()

            # Spammer flag + <1d + default avatar -> score 100 -> auto-ban
            spammer = fake_member(
                7004, "bad_actor", age_hours=2, avatar=None, flags_val=1 << 20
            )
            await security.on_member_join(spammer)
            ban.assert_awaited_once()
            self.assertEqual(ban.await_args.kwargs["delete_message_seconds"], 86400)

    async def test_anti_nuke_webhook_updates_and_unverified_bot(self) -> None:
        guild = self.guild
        security = self.bot.get_cog("Security")
        await self.bot.db.configure(guild.id, nuke_limit=1)

        wh_entries = [
            SimpleNamespace(
                id=801,
                action=discord.AuditLogAction.webhook_create,
                target=SimpleNamespace(id=901, channel_id=201),
                user_id=41,
            ),
            SimpleNamespace(
                id=802,
                action=discord.AuditLogAction.webhook_update,
                target=SimpleNamespace(id=901, channel_id=201),
                user_id=41,
            ),
        ]

        async def webhook_logs(
            self_guild: discord.Guild, **kwargs: object
        ) -> AsyncIterator[SimpleNamespace]:
            for item in reversed(wh_entries):
                yield item

        with (
            patch.object(discord.Guild, "audit_logs", webhook_logs),
            patch.object(discord.Member, "edit", AsyncMock()) as edit,
            patch.object(discord.Member, "send", AsyncMock()) as dm,
        ):
            await security.on_webhooks_update(guild.get_channel(201))
            edit.assert_awaited_once()
            self.assertEqual(edit.await_args.kwargs["roles"], [])
            dm.assert_awaited_once()

        # Unverified bot triggers bot_add audit check
        unverified_bot = MagicMock(spec=discord.Member)
        unverified_bot.id = 7777
        unverified_bot.name = "roguebot"
        unverified_bot.mention = "<@7777>"
        unverified_bot.bot = True
        unverified_bot.guild = guild
        unverified_bot.avatar = None
        unverified_bot.created_at = discord.utils.utcnow()
        unverified_bot.public_flags = discord.PublicUserFlags._from_value(0)
        with patch.object(security, "audit", AsyncMock()) as audit_mock:
            await security.on_member_join(unverified_bot)
            audit_mock.assert_awaited_once_with(
                guild, discord.AuditLogAction.bot_add, 7777
            )

    async def test_lockdown_invites_disabled_and_non_community_fallback(self) -> None:
        lock = Lockdown(self.bot)
        guild = self.guild
        bad_request = discord.HTTPException(
            SimpleNamespace(status=400, reason="Bad Request"),
            "Non-community guild",
        )
        with (
            patch.object(discord.Guild, "fetch_channels", AsyncMock(return_value=[])),
            patch.object(
                discord.Guild, "fetch_roles", AsyncMock(return_value=guild.roles)
            ),
            patch.object(
                self.bot,
                "fetch_guild",
                AsyncMock(
                    return_value=SimpleNamespace(
                        verification_level=discord.VerificationLevel.low,
                        features=[],
                    )
                ),
            ),
            patch.object(discord.Role, "edit", AsyncMock()),
            patch.object(
                discord.Guild,
                "edit",
                AsyncMock(side_effect=[bad_request, None, None]),
            ) as guild_edit,
        ):
            snap, result = await lock.apply(guild, True, "critical raid", 321)
            self.assertEqual(result, "Lockdown active.")
            self.assertFalse(snap.invites_disabled)
            # First call tried invites_disabled=True, second fell back to verification_level only.
            self.assertTrue(guild_edit.await_args_list[0].kwargs["invites_disabled"])
            self.assertEqual(
                guild_edit.await_args_list[1].kwargs["verification_level"],
                discord.VerificationLevel.highest,
            )
            await lock.apply(guild, False, "unlock", 321, expected=321)
            self.assertFalse(guild_edit.await_args_list[2].kwargs["invites_disabled"])

    async def test_honeypot_self_heal_on_channel_update(self) -> None:
        guild = self.guild
        cog = self.bot.get_cog("Antiscam")
        await self.bot.db.configure(
            guild.id, trap=201, trap_warning=555, staff_roles=[101]
        )
        before = SimpleNamespace(
            id=201, guild=guild, name=TRAP_CHANNEL_NAME, position=0
        )
        after = guild.get_channel(201)
        with (
            patch.object(discord.TextChannel, "edit", AsyncMock()) as edit,
            patch.object(discord.TextChannel, "move", AsyncMock()) as move,
            patch.object(
                discord.TextChannel,
                "fetch_message",
                AsyncMock(return_value=SimpleNamespace(id=555)),
            ),
            patch.object(after, "position", 4),
            patch.object(after, "name", "renamed-trap"),
        ):
            await cog.on_guild_channel_update(before, after)
            edit.assert_awaited_once()
            self.assertEqual(edit.await_args.kwargs["name"], TRAP_CHANNEL_NAME)
            move.assert_awaited_once_with(beginning=True, reason="Moonys honeypot")

    async def test_antiscam_homoglyphs_leetspeak_cross_channel_and_impersonation(
        self,
    ) -> None:
        guild = self.guild
        cog = self.bot.get_cog("Antiscam")
        quarantine = self.bot.get_cog("Quarantine")
        await self.bot.db.configure(
            guild.id, trap=999, room=201, quarantine_role=103, staff_roles=[101]
        )

        # Normalization & server-wide scam detection (including forwarded snapshots)
        self.assertEqual(normalize_text("Мr.B3аst").compact, "mrbeast")
        self.assertIsNotNone(server_scam_reason(block("claim mr.b3ast reward now")))
        self.assertIsNotNone(
            server_scam_reason(block("https://stearncommunity.com/gift"))
        )
        self.assertIsNotNone(server_scam_reason(block("free d1scord-nitro here")))
        self.assertIsNotNone(server_scam_reason(block("check МrВеаst bonus")))

        forwarded = block("")
        forwarded.message_snapshots = [block("free d1sc0rd-n1tr0 claim now")]
        self.assertIsNotNone(server_scam_reason(forwarded))

        # Benign messages must NOT false-positive
        self.assertIsNone(server_scam_reason(block("hello everyone how are you")))
        self.assertIsNone(server_scam_reason(block("I watched a MrBeast video today")))
        self.assertIsNone(server_scam_reason(block("I bought a game on steam")))
        self.assertIsNone(
            server_scam_reason(block("https://discord.gift/legitGiftCode123"))
        )

        # Server-wide scam triggers delete + Quarantine
        scam_msg = block("get free d1scord-nitro now")
        scam_msg.guild = guild
        scam_msg.author = guild.get_member(41)
        scam_msg.channel = guild.get_channel(201)
        scam_msg.webhook_id = None
        scam_msg.id = 9100
        scam_msg.delete = AsyncMock()
        with patch.object(quarantine, "open_case", AsyncMock()) as open_case:
            await cog.on_message(scam_msg)
            scam_msg.delete.assert_awaited_once()
            open_case.assert_awaited_once()

        # Cross-channel spam (>= 3 channels in 15s) with link -> deletes all 3 & bans
        msgs = []
        for idx, cid in enumerate((201, 202, 203)):
            m = block(f"join my promo https://spam-site.example/deal {100 + idx}")
            m.guild = guild
            m.author = guild.get_member(42)
            m.channel = SimpleNamespace(id=cid)
            m.webhook_id = None
            m.id = 9200 + idx
            m.delete = AsyncMock()
            msgs.append(m)
        with patch.object(discord.Guild, "ban", AsyncMock()) as ban:
            for m in msgs:
                await cog.on_message(m)
            ban.assert_awaited_once()
            self.assertEqual(ban.await_args.kwargs["delete_message_seconds"], 86400)
            for m in msgs:
                m.delete.assert_awaited_once()

        # Admin/Owner display-name impersonation -> flagged & quarantined
        impersonator = MagicMock(spec=discord.Member)
        impersonator.id = 41
        impersonator.name = "usеr99"  # Cyrillic 'е' imitating owner 'user99'
        impersonator.display_name = "Usеr_99"
        impersonator.global_name = None
        impersonator.mention = "<@41>"
        impersonator.bot = False
        impersonator.guild = guild
        impersonator.roles = [guild.default_role, guild.get_role(102)]
        impersonator.top_role = guild.get_role(102)
        impersonator.guild_permissions = discord.Permissions.none()
        with patch.object(quarantine, "open_case", AsyncMock()) as open_case:
            detected = await cog.check_impersonation(impersonator)
            self.assertTrue(detected)
            open_case.assert_awaited_once()

    async def test_giveaway_validation_bonus_scheduler_payout_and_reroll(self) -> None:
        self.assertEqual(parse_duration("1d12h30m"), 86400 + 12 * 3600 + 1800)
        with self.assertRaises(Problem):
            parse_duration("2s")
        with self.assertRaises(Problem):
            parse_duration("abc")

        guild = self.guild
        cog = self.bot.get_cog("Giveaway")
        now_ts = 1_900_000_000
        cog.clock = lambda: float(now_ts)

        # Save an active giveaway requiring role 102, 7d account, 3d server, 100 MC fee,
        # bonus role 101 (x3 tickets), auto payout 500 MC.
        giveaway = GiveawayData(
            guild_id=guild.id,
            id=88001,
            channel_id=201,
            host_id=99,
            prize="Nitro Classic",
            winners_count=1,
            ends_at=now_ts + 60,
            created_at=now_ts,
            required_role=102,
            min_account_days=7,
            min_server_days=3,
            entry_cost_mooncoin=100,
            bonus_role=101,
            bonus_multiplier=3,
            auto_coin_payout=500,
        )
        await self.bot.db.save(giveaway)

        now_dt = discord.utils.utcnow()

        def make_entrant(
            uid: int, roles: list[int], acc_days: int, srv_days: int
        ) -> MagicMock:
            m = MagicMock(spec=discord.Member)
            m.id = uid
            m.bot = False
            m.guild = guild
            m.roles = [guild.get_role(r) for r in roles]
            m.created_at = now_dt - timedelta(days=acc_days)
            m.joined_at = now_dt - timedelta(days=srv_days)
            return m

        def make_interaction(user: MagicMock) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.user = user
            inter.guild = guild
            inter.guild_id = guild.id
            inter.response.is_done.return_value = True
            inter.followup.send = AsyncMock()
            inter.message = MagicMock()
            inter.message.edit = AsyncMock()
            return inter

        # Fails required_role check
        no_role = make_entrant(41, [100], acc_days=30, srv_days=10)
        with self.assertRaises(Problem):
            await cog.handle_join(make_interaction(no_role), guild, 88001)

        # Fails min_account_days check
        young = make_entrant(41, [100, 102], acc_days=2, srv_days=10)
        with self.assertRaises(Problem):
            await cog.handle_join(make_interaction(young), guild, 88001)

        # Fails min_server_days check
        new_join = make_entrant(41, [100, 102], acc_days=30, srv_days=1)
        with self.assertRaises(Problem):
            await cog.handle_join(make_interaction(new_join), guild, 88001)

        # Fails MoonCoin entry fee check (balance 50 < 100)
        await self.bot.db.save(UserEconomy(guild.id, 41, balance=50))
        poor = make_entrant(41, [100, 102], acc_days=30, srv_days=10)
        with self.assertRaises(Problem):
            await cog.handle_join(make_interaction(poor), guild, 88001)
        self.assertEqual((await self.bot.db.get(UserEconomy, guild.id, 41)).balance, 50)

        # Fund both members & join (41 regular x1, 42 has bonus role 101 -> x3)
        await self.bot.db.save(UserEconomy(guild.id, 41, balance=250))
        await self.bot.db.save(UserEconomy(guild.id, 42, balance=250))
        m41 = make_entrant(41, [100, 102], acc_days=30, srv_days=10)
        m42 = make_entrant(42, [100, 102, 101], acc_days=30, srv_days=10)

        inter41 = make_interaction(m41)
        await cog.handle_join(inter41, guild, 88001)
        inter41.message.edit.assert_awaited_once()
        # Duplicate join rejected and does NOT double-charge
        with self.assertRaises(Problem):
            await cog.handle_join(make_interaction(m41), guild, 88001)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, guild.id, 41)).balance, 150
        )

        await cog.handle_join(make_interaction(m42), guild, 88001)
        saved = await self.bot.db.find(GiveawayData, guild.id, 88001)
        self.assertEqual(saved.entrants, {"41": 1, "42": 3})

        # Verify weighted sampling respects bonus weights and never repeats winners
        picked_two = pick_weighted_winners(saved.entrants, 2, cog.random)
        self.assertEqual(set(picked_two), {41, 42})

        # Advance clock past ends_at and run scheduler tick
        now_ts += 120
        fake_msg = MagicMock()
        fake_msg.edit = AsyncMock()
        with (
            patch.object(self.bot, "get_guild", return_value=guild),
            patch.object(
                discord.TextChannel, "fetch_message", AsyncMock(return_value=fake_msg)
            ),
            patch.object(discord.TextChannel, "send", AsyncMock()) as announce,
        ):
            count = await cog.process_due()
            self.assertEqual(count, 1)
            # Re-running scheduler tick is idempotent (no double payout)
            self.assertEqual(await cog.process_due(), 0)
            fake_msg.edit.assert_awaited_once()
            self.assertTrue(
                fake_msg.edit.await_args.kwargs["view"].children[0].disabled
            )
            announce.assert_awaited_once()

        ended = await self.bot.db.find(GiveawayData, guild.id, 88001)
        self.assertEqual(ended.status, "ended")
        self.assertTrue(ended.paid_out)
        self.assertEqual(len(ended.winners), 1)
        winner_id = ended.winners[0]
        loser_id = 42 if winner_id == 41 else 41
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, guild.id, winner_id)).balance, 650
        )
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, guild.id, loser_id)).balance, 150
        )

        # Verify GiveawayJoinButton custom_id pattern matches dynamic registration
        btn = GiveawayJoinButton(guild.id, 88001)
        self.assertEqual(btn.item.custom_id, f"moonys:gjoin:{guild.id}:88001")

    async def test_giveaway_commands_gcreate_glist_gend_greroll(self) -> None:
        guild = self.guild
        cog = self.bot.get_cog("Giveaway")
        channel = guild.get_channel(201)
        await self.bot.db.configure(guild.id, staff_roles=[101])

        def make_ctx(author: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.guild = guild
            ctx.author = author
            ctx.channel = channel
            ctx.interaction = None
            ctx.send = AsyncMock()
            return ctx

        # Regular member rejected for /gcreate
        with self.assertRaises(Problem):
            await cog.gcreate.callback(
                cog, make_ctx(guild.get_member(41)), "Unauthorized", "10m"
            )

        staff_ctx = make_ctx(guild.get_member(99))
        posted = MagicMock()
        posted.id = 99001
        posted.edit = AsyncMock()
        posted.delete = AsyncMock()

        with patch.object(discord.TextChannel, "send", AsyncMock(return_value=posted)):
            await cog.gcreate.callback(
                cog,
                staff_ctx,
                "MoonCoin Jackpot",
                "15m",
                winners=1,
                channel=channel,
                required_role=guild.get_role(102),
                min_account_days=1,
                min_server_days=0,
                entry_cost_mooncoin=0,
                bonus_role=guild.get_role(101),
                bonus_multiplier=2,
                auto_coin_payout=300,
            )

        posted.edit.assert_awaited_once()
        created = await self.bot.db.find(GiveawayData, guild.id, 99001)
        self.assertIsNotNone(created)
        self.assertEqual(created.prize, "MoonCoin Jackpot")
        self.assertEqual(created.auto_coin_payout, 300)
        self.assertIsInstance(staff_ctx.send.await_args.kwargs["embed"], discord.Embed)

        # /glist displays active giveaway wrapped in EmbedFactory
        list_ctx = make_ctx(guild.get_member(41))
        await cog.glist.callback(cog, list_ctx)
        list_embed = list_ctx.send.await_args.kwargs["embed"]
        self.assertIn("MoonCoin Jackpot", list_embed.description)

        # Seed two entrants, then run /gend and /greroll
        created.entrants = {"41": 1, "42": 1}
        await self.bot.db.save(created)

        end_ctx = make_ctx(guild.get_member(99))
        with (
            patch.object(
                discord.TextChannel, "fetch_message", AsyncMock(return_value=posted)
            ),
            patch.object(discord.TextChannel, "send", AsyncMock()),
        ):
            await cog.gend.callback(cog, end_ctx, "99001")

        ended = await self.bot.db.find(GiveawayData, guild.id, 99001)
        self.assertEqual(ended.status, "ended")
        first_winner = ended.winners[0]
        other_entrant = 42 if first_winner == 41 else 41
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, guild.id, first_winner)).balance, 300
        )

        # /greroll picks the other eligible entrant and does not double-pay auto_coin_payout
        reroll_ctx = make_ctx(guild.get_member(99))
        with patch.object(discord.TextChannel, "send", AsyncMock()) as reroll_post:
            await cog.greroll.callback(cog, reroll_ctx, "99001")
            reroll_post.assert_awaited_once()
        rerolled = await self.bot.db.find(GiveawayData, guild.id, 99001)
        self.assertEqual(rerolled.winners, [other_entrant])
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, guild.id, other_entrant)).balance, 0
        )
