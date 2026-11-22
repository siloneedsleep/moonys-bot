from __future__ import annotations

import unittest
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.antiscam import (
    TRAP_CHANNEL_NAME,
    normalize_text,
    server_scam_reason,
    suspicious,
)
from bot.cogs.giveaway import (
    parse_duration,
    parse_hex_color,
    pick_weighted_winners,
    render_giveaway_embed,
    render_giveaway_header,
    validate_button_label,
    validate_emoji,
    validate_hex_color,
    validate_image_url,
    validate_optional_emoji,
)
from bot.cogs.help import discover_commands
from bot.cogs.owner import render_activity_text, validate_stream_url
from bot.config import DEFAULT_TARGET_GUILD_ID, Settings
from bot.database.models import (
    Appeal,
    Case,
    GiveawayData,
    GiveawayTemplateConfig,
    GuildConfig,
    LockdownSnapshot,
    ServerBackupSnapshot,
    UserEconomy,
)
from bot.main import Moonys
from bot.services.lockdown import MASK, Lockdown, capture, changes
from bot.ui.embed_builder_v2 import (
    EmbedBuilderView,
    EmbedContentModal,
    EmbedFieldModal,
    EmbedMediaModal,
    EmbedMetaModal,
)
from bot.ui.setup_v2 import PAGES, GiveawayThemeModal, SetupView
from bot.ui.views import (
    GiveawayEntrantsView,
    GiveawayJoinButton,
    GiveawayListButton,
    HelpLanguageButton,
    HelpSelect,
    HelpView,
    IncidentButton,
    RulesAgreeButton,
    giveaway_view,
    incident_view,
    parse_button_emoji,
    rules_view,
)
from bot.utils.checks import (
    Handled,
    check_bot_owner,
    check_guild_owner,
    command_guard,
    is_bot_owner,
    is_guild_owner,
)
from bot.utils.discord_io import Problem, RankDenied, failure
from bot.utils.i18n import load_locale, t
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
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])) as sync:
            await self.bot.setup_hook()
            sync.assert_awaited_once_with(
                guild=discord.Object(id=DEFAULT_TARGET_GUILD_ID)
            )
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
        self.assertEqual(len(self.bot.cogs), 18)
        self.assertEqual(len(self.bot.tree.get_commands()), 68)
        self.assertIsNone(self.bot.help_command)
        self.assertIn("bot.cogs.help", self.bot.extensions)
        self.assertIn("bot.cogs.admin", self.bot.extensions)
        self.assertIn("bot.cogs.owner", self.bot.extensions)
        self.assertIn("bot.cogs.utility", self.bot.extensions)
        self.assertIn("bot.cogs.birthday", self.bot.extensions)
        self.assertIn("bot.cogs.emoji_stealer", self.bot.extensions)
        self.assertIn("bot.cogs.greeter", self.bot.extensions)
        self.assertIn("bot.cogs.migration", self.bot.extensions)
        self.assertIn("bot.cogs.moderation", self.bot.extensions)
        self.assertIn("bot.cogs.voice_stay", self.bot.extensions)
        self.assertIn("bot.cogs.autoresponder", self.bot.extensions)
        panel = self.bot.tree.get_command("setup")
        self.assertIsNone(self.bot.get_command("setup"))
        self.assertEqual(
            panel.default_permissions, discord.Permissions(administrator=True)
        )
        for slash_only in (
            "rules",
            "embed",
            "presence",
            "add-event-manager",
            "remove-event-manager",
            "event-managers",
        ):
            self.assertIsNotNone(self.bot.tree.get_command(slash_only))
            self.assertIsNone(self.bot.get_command(slash_only))
        self.assertIsNone(self.bot.tree.get_command("presence-panel"))
        self.assertIsNotNone(self.bot.tree.get_command("lang"))
        wl_group = self.bot.tree.get_command("whitelist")
        self.assertIsInstance(wl_group, discord.app_commands.Group)
        self.assertEqual({c.name for c in wl_group.commands}, {"add", "remove", "list"})
        for name in (
            "addrole",
            "afk",
            "aio",
            "autores",
            "backup",
            "ban",
            "birthday",
            "birthday-config",
            "birthday-list",
            "birthday-remove",
            "birthday-set",
            "clearwarns",
            "restore",
            "roiroom",
            "gconfig",
            "gcreate",
            "gend",
            "greroll",
            "glist",
            "help",
            "invite-security",
            "kick",
            "language",
            "migrate-notice",
            "mute",
            "purge",
            "say",
            "security",
            "serverinfo",
            "setbal",
            "steal",
            "steal-sticker",
            "sync",
            "teleport",
            "tpall",
            "treoroom",
            "unban",
            "unmute",
            "warn",
            "warnings",
            "welcome",
        ):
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
        gview = giveaway_view(100, 8888, count=3)
        self.assertTrue(gview.is_persistent())
        self.assertEqual(len(gview.children), 2)
        self.assertEqual(gview.children[0].item.label, "🎉 Tham gia (3)")
        self.assertEqual(gview.children[0].item.custom_id, "gw_join:8888")
        self.assertEqual(gview.children[1].item.custom_id, "gw_list:8888")
        rview = rules_view(102)
        self.assertTrue(rview.is_persistent())
        self.assertEqual(rview.children[0].item.custom_id, "rules:agree:102")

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
        await self.bot.db.configure(guild.id, join_limit=1)
        with (
            patch.object(security, "panic_change", AsyncMock()) as panic,
            patch.object(discord.Guild, "ban", AsyncMock()) as wave_ban,
        ):
            await security.on_member_join(guild.get_member(41))
            await security.on_member_join(guild.get_member(42))
            panic.assert_awaited_once()
            self.assertTrue(panic.await_args.kwargs["automatic"])
            self.assertGreaterEqual(wave_ban.await_count, 2)

        # Zero-Trust Anti-Nuke: threshold=1 on channel_delete strips immediately and DMs owner
        entry = SimpleNamespace(
            id=1,
            action=discord.AuditLogAction.channel_delete,
            target=discord.Object(201),
            user_id=41,
            created_at=discord.utils.utcnow(),
        )

        async def entries(
            guild: discord.Guild, **kwargs: object
        ) -> AsyncIterator[SimpleNamespace]:
            yield entry

        deleted_channel = SimpleNamespace(id=201, name="general", guild=guild)
        with (
            patch.object(discord.Guild, "audit_logs", entries),
            patch.object(discord.Member, "edit", AsyncMock()) as edit,
            patch.object(discord.Member, "send", AsyncMock()) as dm,
        ):
            await security.on_guild_channel_delete(deleted_channel)
            edit.assert_awaited_once()
            self.assertEqual(edit.await_args.kwargs["roles"], [])
            dm.assert_awaited_once()

            # Duplicate audit ID is ignored
            await security.on_guild_channel_delete(deleted_channel)
            self.assertEqual(edit.await_count, 1)

            # Whitelisted user ID is strictly exempt
            await self.bot.db.configure(guild.id, whitelisted_user_ids=[41])
            entry.id = 2
            await security.on_guild_channel_delete(deleted_channel)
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
        self.assertIn("snapshot", result.lower())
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

        hook = MagicMock()
        hook.id = 901
        hook.delete = AsyncMock()
        wh_entries = [
            SimpleNamespace(
                id=801,
                action=discord.AuditLogAction.webhook_create,
                target=SimpleNamespace(id=901, channel_id=201),
                user_id=41,
                created_at=discord.utils.utcnow(),
            ),
        ]

        async def webhook_logs(
            self_guild: discord.Guild, **kwargs: object
        ) -> AsyncIterator[SimpleNamespace]:
            for item in reversed(wh_entries):
                yield item

        with (
            patch.object(discord.Guild, "audit_logs", webhook_logs),
            patch.object(
                discord.TextChannel, "webhooks", AsyncMock(return_value=[hook])
            ),
            patch.object(discord.Member, "edit", AsyncMock()) as edit,
            patch.object(discord.Member, "send", AsyncMock()) as dm,
        ):
            await security.on_webhooks_update(guild.get_channel(201))
            hook.delete.assert_awaited_once()
            edit.assert_awaited_once()
            self.assertEqual(edit.await_args.kwargs["roles"], [])
            dm.assert_awaited_once()

        # Unauthorized bot join (not in trusted_bot_ids, invited by non-owner 41) -> ban bot & strip inviter
        rogue_bot = MagicMock(spec=discord.Member)
        rogue_bot.id = 7777
        rogue_bot.name = "roguebot"
        rogue_bot.mention = "<@7777>"
        rogue_bot.bot = True
        rogue_bot.guild = guild
        rogue_bot.avatar = None
        rogue_bot.top_role = guild.get_role(102)
        rogue_bot.created_at = discord.utils.utcnow()
        rogue_bot.public_flags = discord.PublicUserFlags._from_value(0)

        bot_entry = SimpleNamespace(
            id=805,
            action=discord.AuditLogAction.bot_add,
            target=SimpleNamespace(id=7777),
            user_id=41,
            created_at=discord.utils.utcnow(),
        )

        async def bot_logs(
            self_guild: discord.Guild, **kwargs: object
        ) -> AsyncIterator[SimpleNamespace]:
            yield bot_entry

        with (
            patch.object(discord.Guild, "audit_logs", bot_logs),
            patch.object(discord.Guild, "ban", AsyncMock()) as ban_mock,
            patch.object(discord.Member, "edit", AsyncMock()) as strip_inviter,
            patch.object(discord.Member, "send", AsyncMock()) as dm_owner,
        ):
            await security.on_member_join(rogue_bot)
            ban_mock.assert_awaited_once()
            self.assertEqual(ban_mock.await_args.args[0].id, 7777)
            strip_inviter.assert_awaited_once()
            self.assertEqual(strip_inviter.await_args.kwargs["roles"], [])
            dm_owner.assert_awaited_once()

        # Trusted bot in trusted_bot_ids is allowed immediately without banning
        await self.bot.db.configure(guild.id, trusted_bot_ids=[7777])
        with patch.object(discord.Guild, "ban", AsyncMock()) as ban_trusted:
            await security.on_member_join(rogue_bot)
            ban_trusted.assert_not_awaited()

        # Untrusted bot invited directly by guild.owner_id (99) is allowed
        await self.bot.db.configure(guild.id, trusted_bot_ids=[])
        bot_entry.id = 806
        bot_entry.user_id = 99
        with (
            patch.object(discord.Guild, "audit_logs", bot_logs),
            patch.object(discord.Guild, "ban", AsyncMock()) as ban_owner_bot,
        ):
            await security.on_member_join(rogue_bot)
            ban_owner_bot.assert_not_awaited()

    async def test_lockdown_invites_disabled_and_non_community_fallback(self) -> None:
        lock = Lockdown(self.bot)
        guild = self.guild
        bad_request = discord.HTTPException(
            SimpleNamespace(status=400, reason="Bad Request"),
            "Non-community guild",
        )
        with (
            patch.object(discord.Guild, "channels", property(lambda _: [])),
            patch.object(discord.Guild, "categories", property(lambda _: [])),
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
            self.assertEqual(result, t("vi", "lockdown.active"))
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
            move.assert_awaited_once_with(
                beginning=True, reason="Kênh bẫy chống scam Moonys"
            )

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
            ended_view = fake_msg.edit.await_args.kwargs["view"]
            self.assertTrue(ended_view.join_button.disabled)
            self.assertEqual(ended_view.join_button.label, "🎊 Đã kết thúc (2)")
            self.assertFalse(ended_view.list_button.disabled)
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
        btn = GiveawayJoinButton(guild.id, 88001, count=2)
        self.assertEqual(btn.item.custom_id, "gw_join:88001")
        self.assertEqual(btn.item.label, "🎉 Tham gia (2)")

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

        # Regular member rejected for /gcreate & /glist with RankDenied("Event Manager")
        with self.assertRaises(RankDenied) as g_err:
            await cog.gcreate.callback(
                cog, make_ctx(guild.get_member(41)), "Unauthorized", "10m"
            )
        self.assertEqual(g_err.exception.rank, "Event Manager")
        with self.assertRaises(RankDenied):
            await cog.glist.callback(cog, make_ctx(guild.get_member(41)))

        staff_ctx = make_ctx(guild.get_member(99))
        posted = MagicMock()
        posted.id = 99001
        posted.edit = AsyncMock()
        posted.delete = AsyncMock()
        posted.add_reaction = AsyncMock()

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

        # Single fast Components V2 card send: no redundant edit and no emoji reactions
        posted.edit.assert_not_awaited()
        posted.add_reaction.assert_not_awaited()
        created = await self.bot.db.find(GiveawayData, guild.id, 99001)
        self.assertIsNotNone(created)
        self.assertEqual(created.prize, "MoonCoin Jackpot")
        self.assertEqual(created.auto_coin_payout, 300)
        self.assertIsInstance(staff_ctx.send.await_args.kwargs["embed"], discord.Embed)

        # Clicking a button with id=0 (from single-send card) resolves giveaway via interaction.message.id
        zero_btn = GiveawayJoinButton(guild.id, 0, count=0)
        zero_inter = MagicMock(spec=discord.Interaction)
        zero_inter.client = self.bot
        zero_inter.guild = guild
        zero_inter.guild_id = guild.id
        zero_inter.user = guild.get_member(42)
        zero_inter.message = posted
        zero_inter.response.is_done.return_value = False
        zero_inter.response.send_message = AsyncMock()
        zero_inter.followup.send = AsyncMock()
        await zero_btn.callback(zero_inter)
        zero_inter.response.send_message.assert_awaited_once()
        self.assertIn(
            "42", (await self.bot.db.find(GiveawayData, guild.id, 99001)).entrants
        )
        posted.edit.assert_awaited_once()

        # /glist displays active giveaway wrapped in EmbedFactory for authorized manager/owner
        list_ctx = make_ctx(guild.get_member(99))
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
        with (
            patch.object(
                discord.TextChannel, "fetch_message", AsyncMock(return_value=posted)
            ),
            patch.object(discord.TextChannel, "send", AsyncMock()) as reroll_post,
        ):
            await cog.greroll.callback(cog, reroll_ctx, "99001")
            reroll_post.assert_awaited_once()
        rerolled = await self.bot.db.find(GiveawayData, guild.id, 99001)
        self.assertEqual(rerolled.winners, [other_entrant])
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, guild.id, other_entrant)).balance, 0
        )

    async def test_dynamic_help_discovery_categories_lookup_and_timeout(self) -> None:
        guild = self.guild
        channel = guild.get_channel(201)
        help_cog = self.bot.get_cog("Help")
        regular = guild.get_member(41)
        admin = guild.get_member(99)  # guild owner -> administrator=True

        def make_ctx(author: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.guild = guild
            ctx.author = author
            ctx.channel = channel
            ctx.interaction = None
            msg = MagicMock(spec=discord.Message)
            msg.edit = AsyncMock()
            ctx.send = AsyncMock(return_value=msg)
            return ctx

        # 1. Overview for regular member hides Admin Setup & admin commands
        reg_ctx = make_ctx(regular)
        await help_cog.help_command.callback(help_cog, reg_ctx, None)
        reg_embed = reg_ctx.send.await_args.kwargs["embed"]
        reg_view = reg_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(reg_view, HelpView)
        self.assertEqual(reg_view.timeout, 60.0)
        self.assertIn("`!`", reg_embed.description)
        select = reg_view.children[0]
        self.assertIsInstance(select, HelpSelect)
        option_keys = [opt.value for opt in select.options]
        self.assertEqual(
            option_keys,
            [
                "overview",
                "security",
                "antiscam",
                "moderation",
                "giveaway",
                "economy",
                "marriage",
                "utility",
            ],
        )
        self.assertNotIn("admin", option_keys)

        # Switching category via Select updates embed with both slash & prefix syntax
        inter = MagicMock(spec=discord.Interaction)
        inter.user = regular
        inter.message = reg_view.message
        inter.response.edit_message = AsyncMock()
        select._values = ["economy"]
        await select.callback(inter)
        econ_embed = inter.response.edit_message.await_args.kwargs["embed"]
        self.assertIn("`/daily`", econ_embed.description)
        self.assertIn("`!daily`", econ_embed.description)
        self.assertNotIn("/gend", econ_embed.description)
        self.assertNotIn("/greroll", econ_embed.description)

        # Non-owner attempting to use Select is rejected
        other_inter = MagicMock(spec=discord.Interaction)
        other_inter.user = admin
        with self.assertRaises(Problem):
            await select.callback(other_inter)

        # Timeout disables Select menu and edits original message
        await reg_view.on_timeout()
        self.assertTrue(select.disabled)
        reg_view.message.edit.assert_awaited_once_with(view=reg_view)

        # 2. Overview for Administrator includes Admin Setup & admin commands
        admin_ctx = make_ctx(admin)
        await help_cog.help_command.callback(help_cog, admin_ctx, None)
        admin_view = admin_ctx.send.await_args.kwargs["view"]
        admin_select = admin_view.children[0]
        self.assertIn("admin", [opt.value for opt in admin_select.options])
        admin_inter = MagicMock(spec=discord.Interaction)
        admin_inter.user = admin
        admin_inter.message = admin_view.message
        admin_inter.response.edit_message = AsyncMock()
        admin_select._values = ["admin"]
        await admin_select.callback(admin_inter)
        admin_embed = admin_inter.response.edit_message.await_args.kwargs["embed"]
        self.assertIn("`/setup`", admin_embed.description)
        self.assertIn("`[Owner Server]`", admin_embed.description)
        self.assertIn("`/say`", admin_embed.description)

        # 3. Single-command lookup: blocked for non-admin on admin commands & unknown commands
        for hidden_cmd in ("setup", "panic", "gend", "greroll", "nonexistent"):
            blocked_ctx = make_ctx(regular)
            await help_cog.help_command.callback(help_cog, blocked_ctx, hidden_cmd)
            warn_embed = blocked_ctx.send.await_args.kwargs["embed"]
            self.assertEqual(warn_embed.color.value, 0xD89A32)  # Tone.WARN

        # Allowed single-command lookup displays syntax, params, cooldown, restriction, perms
        await self.bot.db.configure(
            guild.id, mode="WHITELIST", channels=[], language="en"
        )
        daily_ctx = make_ctx(regular)
        await help_cog.help_command.callback(help_cog, daily_ctx, "!daily")
        daily_embed = daily_ctx.send.await_args.kwargs["embed"]
        self.assertIn("`/daily`", daily_embed.description)
        self.assertIn("`!daily`", daily_embed.description)
        self.assertIn("Once per UTC day", daily_embed.description)
        self.assertIn("WHITELIST", daily_embed.description)
        self.assertIn("Blocked in this channel", daily_embed.description)

        # Owner lookup of /gcreate displays parameters & Event Manager permissions
        gcreate_ctx = make_ctx(admin)
        await help_cog.help_command.callback(help_cog, gcreate_ctx, "/gcreate")
        gcreate_embed = gcreate_ctx.send.await_args.kwargs["embed"]
        self.assertIn("`prize`", gcreate_embed.description)
        self.assertIn("`auto_coin_payout`", gcreate_embed.description)
        self.assertIn("Event Manager", gcreate_embed.description)

        # 4. Autocomplete hides Event Manager & admin commands from regular members
        reg_auto = await help_cog.help_autocomplete(SimpleNamespace(user=regular), "g")
        reg_names = [c.value for c in reg_auto]
        self.assertNotIn("glist", reg_names)
        self.assertNotIn("gend", reg_names)
        self.assertNotIn("greroll", reg_names)

        admin_auto = await help_cog.help_autocomplete(SimpleNamespace(user=admin), "g")
        admin_names = [c.value for c in admin_auto]
        self.assertIn("glist", admin_names)
        self.assertIn("gend", admin_names)
        self.assertIn("greroll", admin_names)

        # 5. Dynamic discovery picks up a newly registered Cog automatically
        class ExtraCog(commands.Cog):
            @commands.command(name="pingtest")
            async def pingtest(self, ctx: commands.Context) -> None:
                """Check latency."""

        await self.bot.add_cog(ExtraCog())
        try:
            found = discover_commands(self.bot)
            self.assertIn("pingtest", found)
            self.assertEqual(found["pingtest"].cog_name, "ExtraCog")
            self.assertEqual(found["pingtest"].description, "Check latency.")
        finally:
            await self.bot.remove_cog("ExtraCog")

    async def test_two_tier_ownership_permissions_and_help_badges(self) -> None:
        guild = self.guild
        channel = guild.get_channel(201)
        regular = guild.get_member(41)
        guild_owner = guild.get_member(99)  # guild.owner_id == 99

        # Create a non-owner guild Administrator
        non_owner_admin = MagicMock(spec=discord.Member)
        non_owner_admin.id = 88
        non_owner_admin.guild = guild
        non_owner_admin.guild_permissions = discord.Permissions(administrator=True)

        # Create a Tier 1 Owner BOT (via Settings.owner_id) who is NOT guild owner
        self.bot.settings = Settings(
            "offline", "!", "", "test", Path(":memory:"), None, owner_id=777
        )
        bot_owner = MagicMock(spec=discord.Member)
        bot_owner.id = 777
        bot_owner.guild = guild
        bot_owner.guild_permissions = discord.Permissions.none()

        # Tier 1 checks: OWNER_ID and dynamic bot.is_owner
        self.assertTrue(await check_bot_owner(self.bot, bot_owner))
        self.assertFalse(await check_bot_owner(self.bot, guild_owner))
        with patch.object(self.bot, "is_owner", AsyncMock(return_value=True)):
            self.assertTrue(await check_bot_owner(self.bot, regular))

        # Tier 2 checks: guild owner & Owner BOT pass; non-owner admin & regular fail
        self.assertTrue(await check_guild_owner(self.bot, guild, guild_owner))
        self.assertTrue(await check_guild_owner(self.bot, guild, bot_owner))
        self.assertFalse(await check_guild_owner(self.bot, guild, non_owner_admin))
        self.assertFalse(await check_guild_owner(self.bot, guild, regular))

        # Dynamic ownership transfer automatically follows guild.owner_id
        with patch.object(guild, "owner_id", 41):
            self.assertTrue(await check_guild_owner(self.bot, guild, regular))
            self.assertFalse(await check_guild_owner(self.bot, guild, guild_owner))

        # Owner BOT bypasses guild-level module disabled & channel restrictions
        await self.bot.db.configure(
            guild.id, economy=False, mode="WHITELIST", channels=[]
        )
        ctx = MagicMock(spec=commands.Context)
        ctx.guild, ctx.author, ctx.bot, ctx.channel = (
            guild,
            bot_owner,
            self.bot,
            channel,
        )
        ctx.command = self.bot.get_command("daily")
        self.assertTrue(await command_guard(ctx))

        # Decorator works on both Slash (Interaction) and Prefix (Context)
        class OwnerTestCog(commands.Cog):
            @commands.hybrid_command(name="botsecret")
            @is_bot_owner()
            async def botsecret(self, c: commands.Context) -> None:
                """Bot owner diagnostic."""

            @commands.command(name="serveronly")
            @is_guild_owner()
            async def serveronly(self, c: commands.Context) -> None:
                """Guild owner tool."""

        await self.bot.add_cog(OwnerTestCog())
        try:
            botsecret = self.bot.get_command("botsecret")
            serveronly = self.bot.get_command("serveronly")

            # Prefix check denial raises RankDenied with clear tier label
            ctx_go = MagicMock(spec=commands.Context)
            ctx_go.bot, ctx_go.guild, ctx_go.author = self.bot, guild, guild_owner
            ctx_go.interaction = None
            ctx_go.command = None
            with self.assertRaises(RankDenied) as bot_exc:
                await botsecret.can_run(ctx_go)
            self.assertEqual(bot_exc.exception.rank, "Owner BOT")

            # failure() renders Danger Embed naming the required rank
            ctx_go.send = AsyncMock()
            await failure(ctx_go, bot_exc.exception)
            denied_embed = ctx_go.send.await_args.kwargs["embed"]
            self.assertEqual(denied_embed.color.value, 0xD64550)  # Tone.DANGER
            self.assertIn("Owner BOT", denied_embed.title)
            self.assertIn("Owner BOT", denied_embed.description)

            # Slash check on HybridCommand app_command denies non-owner, allows Owner BOT
            inter_go = MagicMock(spec=discord.Interaction)
            inter_go.client, inter_go.guild, inter_go.user = (
                self.bot,
                guild,
                guild_owner,
            )
            with self.assertRaises(RankDenied):
                await botsecret.app_command.checks[0](inter_go)

            inter_bo = MagicMock(spec=discord.Interaction)
            inter_bo.client, inter_bo.guild, inter_bo.user = self.bot, guild, bot_owner
            self.assertTrue(await botsecret.app_command.checks[0](inter_bo))

            # Tier 2 prefix check denies non-owner admin, allows guild owner & Owner BOT
            ctx_adm = MagicMock(spec=commands.Context)
            ctx_adm.bot, ctx_adm.guild, ctx_adm.author = (
                self.bot,
                guild,
                non_owner_admin,
            )
            ctx_adm.interaction = None
            ctx_adm.command = None
            with self.assertRaises(RankDenied) as srv_exc:
                await serveronly.can_run(ctx_adm)
            self.assertEqual(srv_exc.exception.rank, "Owner Server")
            self.assertTrue(await serveronly.can_run(ctx_go))

            # Help visibility & [Owner BOT] / [Owner Server] / [Event Manager] badges
            help_cog = self.bot.get_cog("Help")
            vis_admin = await help_cog._visible_commands(non_owner_admin)
            self.assertNotIn("botsecret", vis_admin)
            self.assertNotIn("setup", vis_admin)
            self.assertNotIn("say", vis_admin)
            self.assertNotIn("panic", vis_admin)
            self.assertNotIn("gend", vis_admin)
            self.assertIn("quarantine", vis_admin)

            vis_owner = await help_cog._visible_commands(guild_owner)
            self.assertNotIn("botsecret", vis_owner)
            self.assertIn("setup", vis_owner)
            self.assertIn("say", vis_owner)
            self.assertEqual(vis_owner["setup"].badge, "[Owner Server]")
            self.assertEqual(vis_owner["say"].badge, "[Owner Server]")
            self.assertEqual(vis_owner["gend"].badge, "[Event Manager]")

            vis_bot_owner = await help_cog._visible_commands(bot_owner)
            self.assertIn("botsecret", vis_bot_owner)
            self.assertEqual(vis_bot_owner["botsecret"].badge, "[Owner BOT]")
            self.assertIn("setup", vis_bot_owner)
        finally:
            await self.bot.remove_cog("OwnerTestCog")

    async def test_say_command_plain_embed_reply_and_permissions(self) -> None:
        from contextlib import asynccontextmanager

        from bot.cogs.admin import _resolve_mentions, parse_reply_target, typing_delay

        guild = self.guild
        channel = guild.get_channel(201)
        admin_cog = self.bot.get_cog("Admin")
        guild_owner = guild.get_member(99)
        regular = guild.get_member(41)

        # Bot default allowed_mentions does NOT block user/role mentions globally
        self.assertTrue(self.bot.allowed_mentions.users)
        self.assertTrue(self.bot.allowed_mentions.roles)

        # Smart @username / @rolename auto-resolver preserves @everyone, @here, emails & raw mentions
        self.assertEqual(
            _resolve_mentions(
                guild,
                "Chào @User41 và @staff! @everyone @here email@user41.com <@42>",
            ),
            "Chào <@41> và <@&101>! @everyone @here email@user41.com <@42>",
        )

        # Typing delay bounds & reply target parser (numeric ID + Discord message URL)
        self.assertEqual(typing_delay("hi"), 0.8)
        self.assertAlmostEqual(typing_delay("a" * 50), 2.0)
        self.assertEqual(typing_delay("a" * 200), 3.5)
        self.assertEqual(parse_reply_target("123456789"), (None, None, 123456789))
        self.assertEqual(
            parse_reply_target("https://discord.com/channels/100/201/987654321"),
            (100, 201, 987654321),
        )
        with self.assertRaises(Problem):
            parse_reply_target("not-a-valid-link")

        typing_entered = 0

        @asynccontextmanager
        async def _fake_typing(_self: object) -> AsyncIterator[None]:
            nonlocal typing_entered
            typing_entered += 1
            yield

        def make_interaction(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.user = user
            inter.channel = channel
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock()
            inter.edit_original_response = AsyncMock()
            inter.delete_original_response = AsyncMock()
            inter.followup.send = AsyncMock()
            return inter

        # Regular member denied with RankDenied("Owner Server") on both slash & prefix say
        with self.assertRaises(RankDenied) as exc_info:
            await admin_cog.say.callback(
                admin_cog, make_interaction(regular), "Hello world"
            )
        self.assertEqual(exc_info.exception.rank, "Owner Server")

        reg_ctx = MagicMock(spec=commands.Context)
        reg_ctx.guild, reg_ctx.channel, reg_ctx.author = guild, channel, regular
        with self.assertRaises(RankDenied):
            await admin_cog.say_prefix.callback(admin_cog, reg_ctx, message="hi")

        sent_msg = SimpleNamespace(
            jump_url=f"https://discord.com/channels/{guild.id}/{channel.id}/555"
        )
        # 1. Plain text default (use_embed=False), \n -> newline, typing indicator & auto-deleted ephemeral ack
        inter1 = make_interaction(guild_owner)
        with (
            patch.object(discord.TextChannel, "typing", _fake_typing),
            patch("bot.cogs.admin.asyncio.sleep", AsyncMock()) as sleep_mock,
            patch.object(
                discord.TextChannel, "send", AsyncMock(return_value=sent_msg)
            ) as send_mock,
        ):
            await admin_cog.say.callback(
                admin_cog, inter1, "Dòng 1\\nDòng 2 chào mọi người!"
            )
            send_mock.assert_awaited_once()
            self.assertEqual(
                send_mock.await_args.kwargs["content"],
                "Dòng 1\nDòng 2 chào mọi người!",
            )
            self.assertNotIn("embed", send_mock.await_args.kwargs)
            am = send_mock.await_args.kwargs["allowed_mentions"]
            self.assertTrue(am.everyone)
            self.assertTrue(am.users)
            self.assertTrue(am.roles)
            self.assertTrue(am.replied_user)
            self.assertEqual(typing_entered, 1)
            inter1.response.defer.assert_awaited_once_with(ephemeral=True)
            inter1.edit_original_response.assert_awaited_once_with(content="✅ Đã gửi.")
            inter1.delete_original_response.assert_awaited_once()
            self.assertEqual(sleep_mock.await_args_list[-1].args, (2,))

        # 2. Direct reply via full Discord link + mention_reply=False + attachment + use_embed=True
        inter2 = make_interaction(guild_owner)
        target_msg = MagicMock(spec=discord.Message)
        target_msg.reply = AsyncMock(return_value=sent_msg)
        fake_file = MagicMock(spec=discord.File)
        fake_attachment = MagicMock(spec=discord.Attachment)
        fake_attachment.to_file = AsyncMock(return_value=fake_file)

        with (
            patch.object(discord.TextChannel, "typing", _fake_typing),
            patch("bot.cogs.admin.asyncio.sleep", AsyncMock()),
            patch.object(
                discord.TextChannel,
                "fetch_message",
                AsyncMock(return_value=target_msg),
            ) as fetch_mock,
        ):
            await admin_cog.say.callback(
                admin_cog,
                inter2,
                "Thông báo bảo trì",
                channel=channel,
                reply_to=f"https://discord.com/channels/{guild.id}/{channel.id}/123456789",
                mention_reply=False,
                attachment=fake_attachment,
                use_embed=True,
                title="Thông báo",
            )
            fetch_mock.assert_awaited_once_with(123456789)
            target_msg.reply.assert_awaited_once()
            reply_kwargs = target_msg.reply.await_args.kwargs
            self.assertFalse(reply_kwargs["mention_author"])
            self.assertEqual(reply_kwargs["files"], [fake_file])
            self.assertEqual(reply_kwargs["embed"].title, "Thông báo")
            self.assertEqual(reply_kwargs["embed"].description, "Thông báo bảo trì")
            self.assertNotIn("content", reply_kwargs)

        # 3. Invalid reply link/ID raises Problem
        with self.assertRaises(Problem):
            await admin_cog.say.callback(
                admin_cog,
                make_interaction(guild_owner),
                "Test",
                reply_to="not-a-number",
            )

        # 4. Seamless prefix `say`: deletes invoking message, forwards attachment & native reply reference
        prefix_ctx = MagicMock(spec=commands.Context)
        prefix_ctx.guild = guild
        prefix_ctx.channel = channel
        prefix_ctx.author = guild_owner
        prefix_ctx.message = MagicMock(spec=discord.Message)
        prefix_ctx.message.delete = AsyncMock()
        prefix_ctx.message.attachments = [fake_attachment]
        prefix_ctx.message.reference = SimpleNamespace(
            resolved=target_msg, message_id=123456789
        )
        target_msg.reply.reset_mock()
        fake_attachment.to_file.reset_mock()

        with (
            patch.object(discord.TextChannel, "typing", _fake_typing),
            patch("bot.cogs.admin.asyncio.sleep", AsyncMock()),
        ):
            await admin_cog.say_prefix.callback(
                admin_cog, prefix_ctx, message="Tới chơi đi\\nanh em ơi @user41"
            )
            fake_attachment.to_file.assert_awaited_once()
            prefix_ctx.message.delete.assert_awaited_once()
            target_msg.reply.assert_awaited_once()
            p_kwargs = target_msg.reply.await_args.kwargs
            self.assertTrue(p_kwargs["mention_author"])
            self.assertTrue(p_kwargs["allowed_mentions"].everyone)
            self.assertEqual(p_kwargs["content"], "Tới chơi đi\nanh em ơi <@41>")
            self.assertEqual(p_kwargs["files"], [fake_file])
            self.assertNotIn("embed", p_kwargs)

        # 5. ping_user / ping_role convenience params + missing mention_everyone permission warning
        inter_ping = make_interaction(guild_owner)
        staff_role = guild.get_role(101)
        with (
            patch.object(discord.TextChannel, "typing", _fake_typing),
            patch("bot.cogs.admin.asyncio.sleep", AsyncMock()),
            patch.object(
                discord.TextChannel, "send", AsyncMock(return_value=sent_msg)
            ) as send_ping,
        ):
            await admin_cog.say.callback(
                admin_cog,
                inter_ping,
                "Họp gấp @everyone!",
                ping_user=regular,
                ping_role=staff_role,
            )
            send_ping.assert_awaited_once()
            self.assertEqual(
                send_ping.await_args.kwargs["content"],
                f"<@{regular.id}> <@&{staff_role.id}> Họp gấp @everyone!",
            )
            self.assertTrue(send_ping.await_args.kwargs["allowed_mentions"].everyone)
            ack_content = inter_ping.edit_original_response.await_args.kwargs["content"]
            self.assertIn("✅ Đã gửi.", ack_content)
            self.assertIn("Đề cập @everyone, @here và tất cả vai trò", ack_content)
            inter_ping.delete_original_response.assert_not_awaited()

    async def test_locale_dictionary_parity_placeholders_and_fallback(self) -> None:
        import re

        en = load_locale("en")
        vi = load_locale("vi")
        self.assertEqual(set(en.keys()), set(vi.keys()))
        self.assertGreater(len(en), 150)

        placeholder = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)(?:[^}]*)\}")
        for key in en:
            self.assertEqual(
                set(placeholder.findall(en[key])),
                set(placeholder.findall(vi[key])),
                msg=f"Placeholder mismatch for key: {key}",
            )

        # Primary fallback to Vietnamese ("vi") when a key is missing in another locale
        with patch(
            "bot.utils.i18n.load_locale",
            side_effect=lambda code: {} if code == "en" else vi,
        ):
            self.assertEqual(t("en", "lang.title"), vi["lang.title"])
        # Secondary safety fallback to English if a key were missing in Vietnamese
        with patch(
            "bot.utils.i18n.load_locale",
            side_effect=lambda code: {} if code == "vi" else en,
        ):
            self.assertEqual(t("vi", "lang.title"), en["lang.title"])
        # Default language when lang is omitted/None/invalid is strictly Vietnamese ("vi")
        self.assertEqual(t(None, "lang.title"), vi["lang.title"])
        self.assertEqual(t(key="lang.title"), vi["lang.title"])
        self.assertEqual(t("unknown", "lang.title"), vi["lang.title"])
        self.assertEqual(GuildConfig(55, language="").language, "vi")
        self.assertEqual(GuildConfig(56, language="fr").language, "vi")

        # All slash command descriptions, parameter descriptions & choice names <= 100 chars
        for cmd in self.bot.tree.get_commands():
            self.assertTrue(cmd.description)
            self.assertLessEqual(len(cmd.description), 100)
            for param in getattr(cmd, "parameters", ()):
                self.assertTrue(param.description)
                self.assertLessEqual(len(param.description), 100)
                for choice in getattr(param, "choices", ()):
                    self.assertTrue(choice.name)
                    self.assertLessEqual(len(choice.name), 100)

    async def test_owner_locked_language_switcher_command_setup_and_help(self) -> None:
        guild = self.guild
        channel = guild.get_channel(201)
        admin_cog = self.bot.get_cog("Admin")
        help_cog = self.bot.get_cog("Help")
        regular = guild.get_member(41)
        guild_owner = guild.get_member(99)

        non_owner_admin = MagicMock(spec=discord.Member)
        non_owner_admin.id = 88
        non_owner_admin.guild = guild
        non_owner_admin.guild_permissions = discord.Permissions(administrator=True)

        self.bot.settings = Settings(
            "offline", "!", "", "test", Path(":memory:"), None, owner_id=777
        )
        bot_owner = MagicMock(spec=discord.Member)
        bot_owner.id = 777
        bot_owner.guild = guild
        bot_owner.guild_permissions = discord.Permissions.none()

        # Default server language is Vietnamese ("vi")
        self.assertEqual((await self.bot.db.config(guild.id)).language, "vi")

        def make_ctx(author: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = author
            ctx.channel = channel
            ctx.interaction = None
            msg = MagicMock(spec=discord.Message)
            msg.edit = AsyncMock()
            ctx.send = AsyncMock(return_value=msg)
            return ctx

        # 1. /language rejects regular members & non-owner admins with RankDenied
        for denied_user in (regular, non_owner_admin):
            with self.assertRaises(RankDenied) as exc_info:
                await admin_cog.language.callback(
                    admin_cog, make_ctx(denied_user), "en"
                )
            self.assertEqual(exc_info.exception.rank, "Owner Server")

        # Owner Server switches to English via /language en
        owner_ctx = make_ctx(guild_owner)
        await admin_cog.language.callback(admin_cog, owner_ctx, "en")
        self.assertEqual((await self.bot.db.config(guild.id)).language, "en")
        en_embed = owner_ctx.send.await_args.kwargs["embed"]
        self.assertEqual(en_embed.title, "Server language updated")

        # Owner BOT toggles back to Vietnamese via /lang (no arg -> toggle)
        lang_inter = MagicMock(spec=discord.Interaction)
        lang_inter.client = self.bot
        lang_inter.guild = guild
        lang_inter.user = bot_owner
        lang_inter.response.is_done.return_value = False
        lang_inter.response.send_message = AsyncMock()
        await admin_cog.lang_slash.callback(admin_cog, lang_inter, None)
        self.assertEqual((await self.bot.db.config(guild.id)).language, "vi")
        vi_embed = lang_inter.response.send_message.await_args.kwargs["embed"]
        self.assertEqual(vi_embed.title, "Đã cập nhật ngôn ngữ server")

        # 2. Interactive HelpView language button: locked to Owner Server / Owner BOT
        help_ctx = make_ctx(guild_owner)
        await help_cog.help_command.callback(help_cog, help_ctx, None)
        help_view = help_ctx.send.await_args.kwargs["view"]
        lang_btn = help_view.lang_button
        self.assertIsInstance(lang_btn, HelpLanguageButton)
        self.assertEqual(lang_btn.label, "🌐 Ngôn ngữ: Tiếng Việt / English")

        # Regular member & non-owner admin clicking HelpLanguageButton receive permission denial
        for denied_user in (regular, non_owner_admin):
            bad_inter = MagicMock(spec=discord.Interaction)
            bad_inter.client = self.bot
            bad_inter.guild = guild
            bad_inter.user = denied_user
            bad_inter.message = help_view.message
            with self.assertRaises(RankDenied):
                await lang_btn.callback(bad_inter)
            bad_inter.response.is_done.return_value = False
            bad_inter.response.send_message = AsyncMock()
            await help_view.on_error(bad_inter, RankDenied("Owner Server"), lang_btn)
            self.assertTrue(
                bad_inter.response.send_message.await_args.kwargs["ephemeral"]
            )
            self.assertEqual(
                bad_inter.response.send_message.await_args.kwargs["embed"].color.value,
                0xD64550,
            )

        # Owner Server clicking HelpLanguageButton toggles DB & refreshes Embed + View live
        good_inter = MagicMock(spec=discord.Interaction)
        good_inter.client = self.bot
        good_inter.guild = guild
        good_inter.user = guild_owner
        good_inter.message = help_view.message
        good_inter.response.edit_message = AsyncMock()
        await lang_btn.callback(good_inter)
        self.assertEqual((await self.bot.db.config(guild.id)).language, "en")
        self.assertEqual(lang_btn.label, "🌐 Language: English / Tiếng Việt")
        switched_embed = good_inter.response.edit_message.await_args.kwargs["embed"]
        self.assertEqual(switched_embed.title, "Moonys BOT • Help Center")
        self.assertEqual(help_view.select.placeholder, "Select a category...")

        # 3. SetupView Components V2 includes language button and refreshes in both locales
        for code in ("vi", "en"):
            cfg = GuildConfig(guild.id, language=code)
            for page_idx in range(len(PAGES)):
                sv = SetupView(self.bot, guild_owner.id, cfg, page_idx)
                self.assertLessEqual(sv.total_children_count, 40)

        setup_view = SetupView(
            self.bot, guild_owner.id, await self.bot.db.config(guild.id), 0
        )
        setup_inter = MagicMock(spec=discord.Interaction)
        setup_inter.client = self.bot
        setup_inter.guild = guild
        setup_inter.user = guild_owner
        setup_inter.response.is_done.return_value = False
        setup_inter.response.defer = AsyncMock()
        setup_inter.edit_original_response = AsyncMock()
        await setup_view.update(setup_inter, "language", None)
        self.assertEqual((await self.bot.db.config(guild.id)).language, "vi")
        setup_inter.edit_original_response.assert_awaited_once()

    async def test_owner_presence_command_streaming_rotation_panel_and_help(
        self,
    ) -> None:
        from bot.ui.presence_v2 import (
            STREAMING_ACCENT_COLOR,
            PresenceControlView,
            PresenceEditModal,
        )

        guild = self.guild
        channel = guild.get_channel(201)
        owner_cog = self.bot.get_cog("Owner")
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)

        self.bot.settings = Settings(
            "offline", "!", "", "test", Path(":memory:"), None, owner_id=777
        )
        bot_owner = MagicMock(spec=discord.Member)
        bot_owner.id = 777
        bot_owner.guild = guild
        bot_owner.guild_permissions = discord.Permissions.none()

        # 1. Stream URL validation (Twitch + YouTube with/without www)
        for valid in (
            "https://twitch.tv/moonys",
            "https://www.twitch.tv/moonys",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ",
        ):
            self.assertEqual(validate_stream_url(valid), valid)
        for invalid in (
            None,
            "",
            "http://twitch.tv/moonys",
            "https://twitch.tv/",
            "https://example.com/live",
        ):
            with self.assertRaises(Problem):
                validate_stream_url(invalid)

        # 2. Dynamic placeholder rendering ({servers}, {users}, {prefix}) & 5-minute loop
        self.assertEqual(owner_cog.presence_loop.minutes, 5)
        with patch.object(Moonys, "guilds", property(lambda _: [guild])):
            rendered = render_activity_text(
                "Protecting {servers} servers • {users} users • {prefix}help {raw}",
                self.bot,
            )
            self.assertEqual(rendered, "Protecting 1 servers • 4 users • !help {raw}")

        def make_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.channel = channel
            inter.user = user
            inter.message = MagicMock(spec=discord.Message)
            inter.message.edit = AsyncMock()
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock()
            inter.response.send_modal = AsyncMock()
            inter.edit_original_response = AsyncMock(return_value=inter.message)
            return inter

        # 3. Guild Owner (Tier 2) is rejected on Tier 1 Owner BOT /presence
        with self.assertRaises(RankDenied) as exc_info:
            await owner_cog.presence.callback(owner_cog, make_inter(guild_owner))
        self.assertEqual(exc_info.exception.rank, "Owner BOT")

        # 4. Owner BOT opens Components V2 /presence control panel
        with (
            patch.object(Moonys, "guilds", property(lambda _: [guild])),
            patch.object(self.bot, "change_presence", AsyncMock()) as change_p,
        ):
            open_inter = make_inter(bot_owner)
            await owner_cog.presence.callback(owner_cog, open_inter)
            self.assertTrue(open_inter.response.defer.await_args.kwargs["ephemeral"])
            panel = open_inter.edit_original_response.await_args.kwargs["view"]
            self.assertIsInstance(panel, PresenceControlView)
            self.assertLessEqual(panel.total_children_count, 40)
            payload = panel.to_components()[0]
            self.assertEqual(payload["type"], discord.ComponentType.container.value)
            self.assertIn(
                "Bảng Điều Khiển Trạng Thái Moonys BOT",
                payload["components"][0]["content"],
            )
            self.assertEqual(
                [opt.value for opt in panel.status_select.options],
                ["online", "idle", "dnd", "invisible"],
            )
            self.assertEqual(
                [opt.value for opt in panel.activity_select.options],
                [
                    "custom",
                    "streaming",
                    "playing",
                    "listening",
                    "watching",
                    "competing",
                    "none",
                ],
            )

            # Non-bot-owner clicking Status dropdown is rejected
            with self.assertRaises(RankDenied):
                await panel.status_select.callback(make_inter(guild_owner))

            # Select 1: Change online status -> idle updates DB, applies presence & stops old view
            prev_panel = panel
            st_inter = make_inter(bot_owner)
            panel.status_select._values = ["idle"]
            await panel.status_select.callback(st_inter)
            self.assertEqual((await self.bot.db.presence()).status, "idle")
            self.assertEqual(change_p.await_args.kwargs["status"], discord.Status.idle)
            self.assertTrue(prev_panel.is_finished())
            panel = st_inter.edit_original_response.await_args.kwargs["view"]

            # Select 2: Choosing 'custom' opens Modal directly
            note_inter = make_inter(bot_owner)
            panel.activity_select._values = ["custom"]
            await panel.activity_select.callback(note_inter)
            note_modal = note_inter.response.send_modal.await_args.args[0]
            self.assertIsInstance(note_modal, PresenceEditModal)
            note_modal.text_input._value = (
                "Bảo vệ {servers} server • {users} thành viên"
            )
            note_modal.stream_input._value = ""
            sub_note = make_inter(bot_owner)
            await note_modal.on_submit(sub_note)
            act = change_p.await_args.kwargs["activity"]
            self.assertIsInstance(act, discord.CustomActivity)
            self.assertEqual(act.name, "Bảo vệ 1 server • 4 thành viên")
            panel = sub_note.edit_original_response.await_args.kwargs["view"]
            self.assertIn(
                "Bảo vệ 1 server • 4 thành viên",
                panel.to_components()[0]["components"][0]["content"],
            )

            # Select 2: Choosing 'streaming' opens Modal; invalid URL rejected, valid YouTube/Twitch works
            str_inter = make_inter(bot_owner)
            panel.activity_select._values = ["streaming"]
            await panel.activity_select.callback(str_inter)
            str_modal = str_inter.response.send_modal.await_args.args[0]
            self.assertIsInstance(str_modal, PresenceEditModal)
            str_modal.text_input._value = "Moonys Live {servers}"
            str_modal.stream_input._value = "https://invalid.site/live"
            with self.assertRaises(Problem):
                await str_modal.on_submit(make_inter(bot_owner))

            str_modal.stream_input._value = "https://youtube.com/watch?v=moonys"
            sub_str = make_inter(bot_owner)
            await str_modal.on_submit(sub_str)
            stream_act = change_p.await_args.kwargs["activity"]
            self.assertIsInstance(stream_act, discord.Streaming)
            self.assertEqual(stream_act.url, "https://youtube.com/watch?v=moonys")
            panel = sub_str.edit_original_response.await_args.kwargs["view"]
            self.assertEqual(
                panel.to_components()[0]["accent_color"], STREAMING_ACCENT_COLOR
            )

            # main.py Moonys.on_ready restores persisted streaming presence from DB
            change_p.reset_mock()
            await self.bot.on_ready()
            change_p.assert_awaited_once()
            self.assertIsInstance(
                change_p.await_args.kwargs["activity"], discord.Streaming
            )

            # 5-minute refresh tick updates dynamic {servers}/{users} counters when guild count changes
            guild2 = SimpleNamespace(member_count=10, members=[])
            with patch.object(Moonys, "guilds", property(lambda _: [guild, guild2])):
                self.assertTrue(await owner_cog.tick_presence())
                self.assertEqual(
                    change_p.await_args.kwargs["activity"].name, "Moonys Live 2"
                )
                # No change on immediate next tick -> skipped
                self.assertFalse(await owner_cog.tick_presence())

            # Quick Edit button opens modal directly
            edit_inter = make_inter(bot_owner)
            await panel.edit_button.callback(edit_inter)
            self.assertIsInstance(
                edit_inter.response.send_modal.await_args.args[0], PresenceEditModal
            )

            # Select 2: Choosing 'none' clears activity immediately without modal
            clr_inter = make_inter(bot_owner)
            panel.activity_select._values = ["none"]
            await panel.activity_select.callback(clr_inter)
            self.assertIsNone(change_p.await_args.kwargs["activity"])
            panel = clr_inter.edit_original_response.await_args.kwargs["view"]

            # Close button disables all controls cleanly
            close_inter = make_inter(bot_owner)
            await panel.close_button.callback(close_inter)
            closed_view = close_inter.edit_original_response.await_args.kwargs["view"]
            self.assertTrue(panel.is_finished())
            self.assertTrue(closed_view.status_select.disabled)
            self.assertTrue(closed_view.activity_select.disabled)
            self.assertTrue(closed_view.edit_button.disabled)
            self.assertTrue(closed_view.close_button.disabled)

        # 5. /help displays [Owner BOT] badge for Owner BOT and hides from Guild Owner
        vis_guild_owner = await help_cog._visible_commands(guild_owner)
        self.assertNotIn("presence", vis_guild_owner)
        vis_bot_owner = await help_cog._visible_commands(bot_owner)
        self.assertEqual(vis_bot_owner["presence"].badge, "[Owner BOT]")

    async def test_aesthetic_giveaway_ui_theme_modal_reactions_and_cache_resilience(
        self,
    ) -> None:
        import re
        from datetime import UTC, datetime

        guild = self.guild
        cog = self.bot.get_cog("Giveaway")
        guild_owner = guild.get_member(99)

        # 1. URL & custom Discord emoji validation
        self.assertEqual(
            validate_image_url("https://cdn.example.com/divider.gif"),
            "https://cdn.example.com/divider.gif",
        )
        self.assertIsNone(validate_image_url("   "))
        with self.assertRaises(Problem):
            validate_image_url("ftp://bad.example/img.png")

        self.assertEqual(
            validate_emoji("<a:gw_star:123456789012345678>", "🎉"),
            "<a:gw_star:123456789012345678>",
        )
        self.assertEqual(validate_emoji("✨", "🎉"), "✨")
        with self.assertRaises(Problem):
            validate_emoji("not-an-emoji", "🎉")

        # 2. /setup GiveawayThemeModal persists guild defaults
        setup_view = SetupView(
            self.bot, guild_owner.id, await self.bot.db.config(guild.id), 0
        )
        theme_modal = GiveawayThemeModal(setup_view, await self.bot.db.config(guild.id))
        theme_modal.banner._value = "https://cdn.example.com/purple-divider.png"
        theme_modal.thumbnail._value = "https://cdn.example.com/thumb.png"
        theme_modal.header_emoji._value = "<a:moon_gw:123456789012345678>"
        theme_modal.bullet_emoji._value = "<:star_dot:987654321098765432>"

        setup_inter = MagicMock(spec=discord.Interaction)
        setup_inter.client = self.bot
        setup_inter.guild = guild
        setup_inter.user = guild_owner
        setup_inter.response.is_done.return_value = False
        setup_inter.response.defer = AsyncMock()
        setup_inter.edit_original_response = AsyncMock()
        await theme_modal.on_submit(setup_inter)

        cfg = await self.bot.db.config(guild.id)
        self.assertEqual(
            cfg.giveaway_banner_url, "https://cdn.example.com/purple-divider.png"
        )
        self.assertEqual(
            cfg.giveaway_thumbnail_url, "https://cdn.example.com/thumb.png"
        )
        self.assertEqual(cfg.giveaway_header_emoji, "<a:moon_gw:123456789012345678>")
        self.assertEqual(cfg.giveaway_bullet_emoji, "<:star_dot:987654321098765432>")

        # 3. Aesthetic card layout (active & ended) + per-giveaway override
        ends_ts = 1_794_405_720
        gw = GiveawayData(
            guild_id=guild.id,
            id=77001,
            channel_id=201,
            host_id=99,
            prize="Nitro Boost 1 Tháng",
            winners_count=2,
            ends_at=ends_ts,
            created_at=ends_ts - 3600,
            entrants={"41": 1, "42": 1},
            thumbnail_url="https://cdn.example.com/override-thumb.png",
        )
        header_active = render_giveaway_header(gw, cfg, "vi")
        self.assertEqual(
            header_active,
            "<a:moon_gw:123456789012345678> **Giveaway đang diễn ra** <a:moon_gw:123456789012345678>",
        )
        embed_active = render_giveaway_embed(gw, "vi", guild=guild, config=cfg)
        self.assertEqual(embed_active.author.name, guild.name)
        self.assertEqual(embed_active.title, "✨ Giveaway bắt đầu ✨")
        self.assertIn("**Nitro Boost 1 Tháng**", embed_active.description)
        self.assertIn(
            f"<:star_dot:987654321098765432> **Kết thúc:** <t:{ends_ts}:R>",
            embed_active.description,
        )
        self.assertIn("**Người tham gia:** 2", embed_active.description)
        self.assertEqual(
            embed_active.thumbnail.url, "https://cdn.example.com/override-thumb.png"
        )
        self.assertEqual(
            embed_active.image.url, "https://cdn.example.com/purple-divider.png"
        )
        self.assertEqual(embed_active.footer.text, "Ꮺ ָ࣪ ˖ 2 người thắng")
        self.assertEqual(
            embed_active.timestamp,
            datetime.fromtimestamp(ends_ts, tz=UTC),
        )

        # Ended state
        gw.status = "ended"
        gw.winners = [41]
        self.assertIn("Giveaway đã kết thúc", render_giveaway_header(gw, cfg, "vi"))
        embed_ended = render_giveaway_embed(gw, "vi", guild=guild, config=cfg)
        self.assertEqual(embed_ended.title, "✨ Giveaway đã kết thúc ✨")
        self.assertIn("`Đã kết thúc`", embed_ended.description)
        self.assertIn("**Người chiến thắng:** <@41>", embed_ended.description)

        # 4. DynamicItem matches gw_join:<id>, gw:join:<id>, AND legacy moonys:gjoin:<guild>:<id>
        for raw_cid, exp_msg in (
            ("gw_join:77001", 77001),
            ("gw:join:77001", 77001),
            ("moonys:gjoin:100:77001", 77001),
        ):
            m = re.fullmatch(
                GiveawayJoinButton.__discord_ui_compiled_template__, raw_cid
            )
            self.assertIsNotNone(m)
            rebuilt = await GiveawayJoinButton.from_custom_id(
                SimpleNamespace(guild_id=guild.id), MagicMock(), m
            )
            self.assertEqual(rebuilt.giveaway, exp_msg)

        # 5. Reaction listeners removed (Components V2 buttons only) + button join/leave + burst coalescing
        self.assertFalse(hasattr(cog, "on_raw_reaction_add"))
        self.assertFalse(hasattr(cog, "on_raw_reaction_remove"))
        gw_live = GiveawayData(
            guild_id=guild.id,
            id=77002,
            channel_id=201,
            host_id=99,
            prize="Free Role",
            winners_count=1,
            ends_at=int(cog.clock()) + 3600,
            created_at=int(cog.clock()),
        )
        await self.bot.db.save(gw_live)

        card_msg = MagicMock()
        card_msg.id = 77002
        card_msg.edit = AsyncMock()

        def _make_btn_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.guild_id = guild.id
            inter.user = user
            inter.message = card_msg
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock()
            inter.response.send_message = AsyncMock()
            inter.followup.send = AsyncMock()
            return inter

        with (
            patch.object(self.bot, "get_guild", return_value=guild),
            patch.object(
                discord.TextChannel, "fetch_message", AsyncMock(return_value=card_msg)
            ),
        ):
            # User 41 joins via Components V2 button -> immediate direct response (no defer) & card update
            join_inter = _make_btn_inter(guild.get_member(41))
            await cog.handle_join(join_inter, guild, 77002)
            join_inter.response.defer.assert_not_awaited()
            join_inter.response.send_message.assert_awaited_once()
            saved = await self.bot.db.find(GiveawayData, guild.id, 77002)
            self.assertEqual(saved.entrants, {"41": 1})
            btn_label = card_msg.edit.await_args.kwargs["view"].join_button.label
            self.assertEqual(btn_label, "🎉 Tham gia (1)")

            # Immediate burst second click (User 41 leaves) responds instantly & coalesces card edit
            leave_inter = _make_btn_inter(guild.get_member(41))
            await cog.handle_join(leave_inter, guild, 77002)
            leave_inter.response.send_message.assert_awaited_once()
            saved = await self.bot.db.find(GiveawayData, guild.id, 77002)
            self.assertEqual(saved.entrants, {})
            self.assertEqual(card_msg.edit.await_count, 1)
            self.assertIn((guild.id, 77002), cog._pending_cards)

            # Uncached valid entrant (ID 55555 not in guild.members) is NOT dropped on finalize
            saved.entrants = {"55555": 1}
            await self.bot.db.save(saved)
            fetched_member = SimpleNamespace(id=55555, bot=False)
            with (
                patch.object(
                    discord.Guild,
                    "fetch_member",
                    AsyncMock(return_value=fetched_member),
                ),
                patch.object(discord.TextChannel, "send", AsyncMock()),
            ):
                ended = await cog.finalize(guild, 77002, scheduled=False)
                self.assertEqual(ended.winners, [55555])
                self.assertNotIn((guild.id, 77002), cog._pending_cards)

    async def test_gconfig_live_preview_modals_reset_and_entrants_list_pagination(
        self,
    ) -> None:
        import re
        import sys

        gw_mod = sys.modules["bot.cogs.giveaway"]
        guild = self.guild
        cog = self.bot.get_cog("Giveaway")
        help_cog = self.bot.get_cog("Help")
        member_regular = guild.get_member(41)
        member_admin = guild.get_member(42)
        guild_owner = guild.get_member(99)
        bot_owner = MagicMock(spec=discord.Member)
        bot_owner.id = 777
        bot_owner.guild = guild
        bot_owner.guild_permissions = discord.Permissions.none()

        # 1. Validators (hex color, custom Discord emoji, button label)
        self.assertEqual(validate_hex_color("#c8b6ff"), "#C8B6FF")
        self.assertEqual(validate_hex_color("c8b6ff"), "#C8B6FF")
        self.assertEqual(parse_hex_color("#C8B6FF"), discord.Color(0xC8B6FF))
        with self.assertRaises(Problem):
            validate_hex_color("#GGGGGG")
        self.assertEqual(
            validate_optional_emoji("<:flower:123456789012345678>"),
            "<:flower:123456789012345678>",
        )
        self.assertEqual(
            validate_optional_emoji("<a:sparkle:987654321098765432>"),
            "<a:sparkle:987654321098765432>",
        )
        self.assertEqual(validate_optional_emoji("🎁"), "🎁")
        self.assertIsNone(validate_optional_emoji("   "))
        for bad_emoji in ("plain_text", "<:🎉:notanint>"):
            with self.assertRaises(Problem):
                validate_optional_emoji(bad_emoji)
        parsed_custom = parse_button_emoji("<:flower:123456789012345678>")
        self.assertIsNotNone(parsed_custom)
        self.assertTrue(parsed_custom.is_custom_emoji())
        self.assertEqual(parsed_custom.id, 123456789012345678)
        self.assertEqual(validate_button_label("  Join Now  "), "Join Now")
        with self.assertRaises(Problem):
            validate_button_label("   ")

        # 2. 2-tier ownership lock on /gconfig (Owner Server + Owner BOT only)
        def _make_ctx(author: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = author
            ctx.interaction = None
            preview_msg = MagicMock()
            preview_msg.edit = AsyncMock()
            ctx.send = AsyncMock(return_value=preview_msg)
            return ctx

        for denied in (member_regular, member_admin):
            with self.assertRaises(RankDenied) as err:
                await cog.gconfig.callback(cog, _make_ctx(denied))
            self.assertEqual(err.exception.rank, "Event Manager")

        # Owner BOT bypasses guild ownership check
        with patch.object(self.bot, "is_owner", AsyncMock(return_value=True)):
            bot_owner_ctx = _make_ctx(bot_owner)
            await cog.gconfig.callback(cog, bot_owner_ctx)
            self.assertIsInstance(
                bot_owner_ctx.send.await_args.kwargs["view"],
                gw_mod.GiveawayConfigView,
            )

        # Guild Owner opens live preview dashboard (Components V2 LayoutView)
        owner_ctx = _make_ctx(guild_owner)
        await cog.gconfig.callback(cog, owner_ctx)
        send_kwargs = owner_ctx.send.await_args.kwargs
        self.assertTrue(send_kwargs["ephemeral"])
        panel_view = send_kwargs["view"]
        self.assertIsInstance(panel_view, gw_mod.GiveawayConfigView)
        self.assertIsInstance(panel_view, discord.ui.LayoutView)
        # Embedded ActionRow inside Container has 2 disabled preview buttons (Join & List)
        row0 = list(panel_view.action_row.children)
        self.assertEqual(len(row0), 2)
        self.assertTrue(all(c.disabled for c in row0))

        # Non-owner clicking panel button is rejected
        def _action_btn(action: str) -> discord.ui.Button:
            return next(
                c
                for c in panel_view.walk_children()
                if getattr(c, "action", None) == action
            )

        def _make_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.user = user
            inter.message = panel_view.message
            inter.response.is_done.return_value = False
            inter.response.send_modal = AsyncMock()
            inter.response.edit_message = AsyncMock()
            inter.edit_original_response = AsyncMock()
            return inter

        with self.assertRaises(RankDenied):
            await panel_view.interaction_check(_make_inter(member_admin))

        # 3. Modal 1: Header & Titles
        h_inter = _make_inter(guild_owner)
        await _action_btn("header").callback(h_inter)
        header_modal = h_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(header_modal, gw_mod.GConfigHeaderModal)
        header_modal.outside_active._value = "🌸 **Moonys Giveaway Live** 🌸"
        header_modal.outside_ended._value = "🌙 **Moonys Giveaway Ended** 🌙"
        header_modal.title_active._value = "✨ Giveaway started ✨"
        header_modal.title_ended._value = "✨ Giveaway ended ✨"
        header_modal.prize_template._value = "✶⋆.° {prize} ɞ ┼ .₊"
        sub_h = _make_inter(guild_owner)
        await header_modal.on_submit(sub_h)
        h_view = sub_h.response.edit_message.await_args.kwargs["view"]
        self.assertEqual(h_view.outside_text, "🌸 **Moonys Giveaway Live** 🌸")
        self.assertIn("## ✨ Giveaway started ✨", h_view.full_text)
        self.assertIn("### ✶⋆.° Discord Nitro Boost ɞ ┼ .₊", h_view.full_text)

        # 4. Modal 2: Icons & Detail Lines
        f_inter = _make_inter(guild_owner)
        await _action_btn("fields").callback(f_inter)
        fields_modal = f_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(fields_modal, gw_mod.GConfigFieldsModal)
        fields_modal.host_line._value = "💐 **Host:** {host}"
        fields_modal.ends_line._value = "⏰ **Ends:** {time}"
        fields_modal.entrants_line._value = "🎟️ **Entries:** **{count}**"
        fields_modal.winners_line._value = "🏆 **Winner(s):** {winners}"
        fields_modal.footer_template._value = "{winners_count} winners • Moonys Custom"
        sub_f = _make_inter(guild_owner)
        await fields_modal.on_submit(sub_f)
        f_view = sub_f.response.edit_message.await_args.kwargs["view"]
        self.assertIn("💐 **Host:** <@99>", f_view.full_text)
        self.assertIn("🎟️ **Entries:** **2**", f_view.full_text)
        self.assertIn("-# 1 winners • Moonys Custom", f_view.full_text)

        # 5. Modal 3: GIF Banner, Thumbnail, Hex Color & Footer Icon
        m_inter = _make_inter(guild_owner)
        await _action_btn("media").callback(m_inter)
        media_modal = m_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(media_modal, gw_mod.GConfigMediaModal)
        media_modal.banner_url._value = "https://cdn.example.com/pastel.gif"
        media_modal.thumbnail_url._value = "https://cdn.example.com/ribbon.png"
        media_modal.embed_color._value = "#C8B6FF"
        media_modal.ended_status_text._value = "`Finished`"
        media_modal.footer_icon_url._value = "https://cdn.example.com/ficon.png"
        sub_m = _make_inter(guild_owner)
        await media_modal.on_submit(sub_m)
        m_view = sub_m.response.edit_message.await_args.kwargs["view"]
        self.assertEqual(m_view.accent_color, 0xC8B6FF)
        self.assertEqual(m_view.banner_url, "https://cdn.example.com/pastel.gif")
        self.assertEqual(m_view.thumbnail_url, "https://cdn.example.com/ribbon.png")
        self.assertTrue(
            any(
                isinstance(c, discord.ui.Section)
                and isinstance(c.accessory, discord.ui.Thumbnail)
                for c in m_view.walk_children()
            )
        )
        self.assertTrue(
            any(isinstance(c, discord.ui.MediaGallery) for c in m_view.walk_children())
        )

        # Invalid hex rejected cleanly
        media_modal.embed_color._value = "not-a-color"
        with self.assertRaises(Problem):
            await media_modal.on_submit(_make_inter(guild_owner))

        # 6. Modal 4: Custom Join & List Buttons + Requirements Line
        b_inter = _make_inter(guild_owner)
        await _action_btn("buttons").callback(b_inter)
        btn_modal = b_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(btn_modal, gw_mod.GConfigButtonsModal)
        btn_modal.join_emoji._value = "<:flower:123456789012345678>"
        btn_modal.join_label._value = "Tham Gia"
        btn_modal.list_emoji._value = "<a:list:987654321098765432>"
        btn_modal.list_label._value = "Danh Sách"
        btn_modal.requirements_line._value = "🔒 **Req:** {req}"
        sub_b = _make_inter(guild_owner)
        await btn_modal.on_submit(sub_b)

        cfg = await self.bot.db.config(guild.id)
        self.assertTrue(cfg.giveaway_template.customized)
        self.assertEqual(
            cfg.giveaway_template.join_button_emoji, "<:flower:123456789012345678>"
        )
        self.assertEqual(cfg.giveaway_template.list_button_label, "Danh Sách")

        # Preview buttons and real persistent GiveawayCardView reflect custom emojis & labels
        new_row0 = list(panel_view.action_row.children)
        self.assertEqual(new_row0[0].label, "Tham Gia (2)")
        self.assertEqual(new_row0[0].emoji.id, 123456789012345678)
        self.assertEqual(new_row0[1].label, "Danh Sách")
        self.assertEqual(new_row0[1].emoji.id, 987654321098765432)

        live_view = giveaway_view(
            guild.id, 77050, count=5, lang="vi", template=cfg.giveaway_template
        )
        self.assertTrue(live_view.is_persistent())
        self.assertEqual(live_view.children[0].item.label, "Tham Gia (5)")
        self.assertEqual(live_view.children[0].item.emoji.id, 123456789012345678)
        self.assertEqual(live_view.children[0].item.custom_id, "gw_join:77050")
        self.assertEqual(live_view.children[1].item.label, "Danh Sách")
        self.assertEqual(live_view.children[1].item.emoji.id, 987654321098765432)
        self.assertEqual(live_view.children[1].item.custom_id, "gw_list:77050")

        # Also verify GiveawayCardView fallback without Section/Thumbnail when no thumbnail or guild icon exists
        card_no_thumb = gw_mod.render_giveaway_card(
            GiveawayData(
                guild_id=guild.id,
                id=77051,
                channel_id=201,
                host_id=99,
                prize="Clean Card",
                winners_count=1,
                ends_at=int(cog.clock()) + 1800,
                created_at=int(cog.clock()),
            ),
            "vi",
            guild=None,
            template=GiveawayTemplateConfig(thumbnail_url=None, banner_url=None),
        )
        self.assertTrue(card_no_thumb.is_persistent())
        self.assertIsNone(card_no_thumb.thumbnail_url)
        self.assertFalse(
            any(
                isinstance(c, discord.ui.Section) for c in card_no_thumb.walk_children()
            )
        )

        # 7. Toggle Active <-> Ended preview state
        tog_inter = _make_inter(guild_owner)
        await _action_btn("toggle_state").callback(tog_inter)
        self.assertTrue(panel_view.preview_ended)
        tog_view = tog_inter.response.edit_message.await_args.kwargs["view"]
        self.assertEqual(tog_view.outside_text, "🌙 **Moonys Giveaway Ended** 🌙")
        self.assertIn("## ✨ Giveaway ended ✨", tog_view.full_text)
        self.assertIn("`Finished`", tog_view.full_text)
        self.assertIn("🏆 **Winner(s):** <@99>", tog_view.full_text)
        self.assertEqual(tog_view.join_button.label, "🎊 Đã kết thúc (2)")

        # 8. Reset Defaults button restores default template
        reset_inter = _make_inter(guild_owner)
        await _action_btn("reset").callback(reset_inter)
        reset_cfg = await self.bot.db.config(guild.id)
        self.assertIsInstance(reset_cfg.giveaway_template, GiveawayTemplateConfig)
        self.assertFalse(reset_cfg.giveaway_template.customized)
        self.assertEqual(reset_cfg.giveaway_template.embed_color, "#6762D4")

        # Timeout disables all interactive controls
        await panel_view.on_timeout()
        self.assertTrue(
            all(
                c.disabled for c in panel_view.walk_children() if hasattr(c, "disabled")
            )
        )
        panel_view.message.edit.assert_awaited()

        # 9. Persistent [List] button DynamicItem + handle_list + pagination
        match = re.fullmatch(
            GiveawayListButton.__discord_ui_compiled_template__, "gw_list:77050"
        )
        self.assertIsNotNone(match)
        rebuilt_list = await GiveawayListButton.from_custom_id(
            SimpleNamespace(guild_id=guild.id), MagicMock(), match
        )
        self.assertEqual(rebuilt_list.giveaway, 77050)

        def _make_list_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.user = user
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock()
            inter.response.send_message = AsyncMock()
            inter.response.edit_message = AsyncMock()
            inter.edit_original_response = AsyncMock()
            sent_msg = MagicMock()
            sent_msg.edit = AsyncMock()
            inter.message = sent_msg
            inter.followup.send = AsyncMock(return_value=sent_msg)
            return inter

        # Empty giveaway entrants
        gw_list_data = GiveawayData(
            guild_id=guild.id,
            id=77050,
            channel_id=201,
            host_id=99,
            prize="Nitro Classic",
            winners_count=1,
            ends_at=int(cog.clock()) + 3600,
            created_at=int(cog.clock()),
            entrants={},
        )
        await self.bot.db.save(gw_list_data)
        empty_inter = _make_list_inter(member_regular)
        empty_inter.response.is_done.return_value = True
        await cog.handle_list(empty_inter, guild, 77050)
        self.assertTrue(empty_inter.followup.send.await_args.kwargs["ephemeral"])
        self.assertIn(
            t("vi", "giveaway.list_modal.empty"),
            empty_inter.followup.send.await_args.kwargs["embed"].description,
        )

        # Single-page weighted entrants (direct response, no defer round-trip)
        gw_list_data.entrants = {"41": 3, "42": 1}
        await self.bot.db.save(gw_list_data)
        small_inter = _make_list_inter(member_regular)
        await cog.handle_list(small_inter, guild, 77050)
        small_inter.response.defer.assert_not_awaited()
        small_kwargs = small_inter.response.send_message.await_args.kwargs
        self.assertTrue(small_kwargs["ephemeral"])
        self.assertNotIn("view", small_kwargs)
        desc = small_kwargs["embed"].description
        self.assertIn("<@41>", desc)
        self.assertIn("×3", desc)
        self.assertIn("75.0%", desc)
        self.assertLess(desc.index("<@41>"), desc.index("<@42>"))

        # Multi-page entrants (18 > 15 per page) with GiveawayEntrantsView (direct response)
        gw_list_data.entrants = {str(1000 + i): 2 if i == 0 else 1 for i in range(18)}
        await self.bot.db.save(gw_list_data)
        paged_inter = _make_list_inter(member_regular)
        await cog.handle_list(paged_inter, guild, 77050)
        paged_inter.response.defer.assert_not_awaited()
        paged_kwargs = paged_inter.response.send_message.await_args.kwargs
        self.assertTrue(paged_kwargs["ephemeral"])
        entrants_view = paged_kwargs["view"]
        self.assertIsInstance(entrants_view, GiveawayEntrantsView)
        self.assertEqual(len(entrants_view.pages), 2)
        self.assertTrue(entrants_view.prev_button.disabled)
        self.assertFalse(entrants_view.next_button.disabled)

        # Another user cannot flip someone else's ephemeral list view
        other_inter = _make_list_inter(member_admin)
        with self.assertRaises(Problem):
            await entrants_view.next_button.callback(other_inter)

        # Next page -> Page 2/2, then Prev -> Page 1/2, then timeout
        next_inter = _make_list_inter(member_regular)
        await entrants_view.next_button.callback(next_inter)
        self.assertEqual(entrants_view.index, 1)
        self.assertFalse(entrants_view.prev_button.disabled)
        self.assertTrue(entrants_view.next_button.disabled)
        self.assertIn(
            "**18.**",
            next_inter.response.edit_message.await_args.kwargs["embed"].description,
        )

        prev_inter = _make_list_inter(member_regular)
        await entrants_view.prev_button.callback(prev_inter)
        self.assertEqual(entrants_view.index, 0)
        self.assertTrue(entrants_view.prev_button.disabled)
        self.assertFalse(entrants_view.next_button.disabled)

        await entrants_view.on_timeout()
        self.assertTrue(all(c.disabled for c in entrants_view.children))

        # 10. /help shows /gconfig with [Event Manager] badge only to Event Manager, Owner Server & Owner BOT
        self.assertNotIn("gconfig", await help_cog._visible_commands(member_regular))
        self.assertNotIn("gconfig", await help_cog._visible_commands(member_admin))
        owner_vis = await help_cog._visible_commands(guild_owner)
        self.assertEqual(owner_vis["gconfig"].badge, "[Event Manager]")
        with patch.object(self.bot, "is_owner", AsyncMock(return_value=True)):
            bot_vis = await help_cog._visible_commands(bot_owner)
            self.assertEqual(bot_vis["gconfig"].badge, "[Event Manager]")

    async def test_zero_trust_whitelist_escalation_punishment_and_mass_mod(
        self,
    ) -> None:
        guild = self.guild
        security = self.bot.get_cog("Security")
        member_regular = guild.get_member(41)
        guild_owner = guild.get_member(99)

        non_owner_admin = MagicMock(spec=discord.Member)
        non_owner_admin.id = 88
        non_owner_admin.guild = guild
        non_owner_admin.mention = "<@88>"
        non_owner_admin.top_role = guild.get_role(102)
        non_owner_admin.roles = [guild.default_role, guild.get_role(102)]
        non_owner_admin.guild_permissions = discord.Permissions(administrator=True)

        self.bot.settings = Settings(
            "offline", "!", "", "test", Path(":memory:"), None, owner_id=777
        )
        bot_owner = MagicMock(spec=discord.Member)
        bot_owner.id = 777
        bot_owner.guild = guild
        bot_owner.guild_permissions = discord.Permissions.none()

        def _make_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.user = user
            inter.response.is_done.return_value = False
            inter.response.send_message = AsyncMock()
            inter.followup.send = AsyncMock()
            return inter

        # 1. /whitelist strictly denies regular members AND non-owner Admins
        for denied in (member_regular, non_owner_admin):
            with self.assertRaises(RankDenied) as err:
                await security.whitelist_add.callback(
                    security, _make_inter(denied), member_regular
                )
            self.assertEqual(err.exception.rank, "Owner Server")
            with self.assertRaises(RankDenied):
                await security.whitelist_list.callback(security, _make_inter(denied))

        # Owner Server adds human & bot to whitelist, lists, then removes
        bot_target = SimpleNamespace(id=5555, mention="<@5555>", bot=True)
        await security.whitelist_add.callback(
            security, _make_inter(guild_owner), member_regular
        )
        await security.whitelist_add.callback(
            security, _make_inter(bot_owner), bot_target
        )
        cfg = await self.bot.db.config(guild.id)
        self.assertIn(41, cfg.whitelisted_user_ids)
        self.assertIn(5555, cfg.trusted_bot_ids)

        list_inter = _make_inter(guild_owner)
        await security.whitelist_list.callback(security, list_inter)
        list_embed = list_inter.response.send_message.await_args.kwargs["embed"]
        self.assertIn("<@41>", list_embed.description)
        self.assertIn("<@5555>", list_embed.description)
        self.assertIn("Tước toàn bộ Role", list_embed.description)

        await security.whitelist_remove.callback(
            security, _make_inter(guild_owner), member_regular
        )
        self.assertNotIn(41, (await self.bot.db.config(guild.id)).whitelisted_user_ids)

        # 2. Dangerous permission escalation on role_update reverts role & strips non-whitelisted actor
        before_role = MagicMock(spec=discord.Role)
        before_role.id = 102
        before_role.name = "Ordinary"
        before_role.guild = guild
        before_role.permissions = discord.Permissions(send_messages=True)

        after_role = MagicMock(spec=discord.Role)
        after_role.id = 102
        after_role.name = "Ordinary"
        after_role.mention = "<@&102>"
        after_role.guild = guild
        after_role.permissions = discord.Permissions(
            send_messages=True, administrator=True, ban_members=True
        )
        after_role.edit = AsyncMock()

        esc_entry = SimpleNamespace(
            id=910,
            action=discord.AuditLogAction.role_update,
            target=SimpleNamespace(id=102),
            user_id=41,
            created_at=discord.utils.utcnow(),
        )

        async def esc_logs(
            self_guild: discord.Guild, **kwargs: object
        ) -> AsyncIterator[SimpleNamespace]:
            yield esc_entry

        with (
            patch.object(discord.Guild, "audit_logs", esc_logs),
            patch.object(discord.Member, "edit", AsyncMock()) as strip_actor,
            patch.object(discord.Member, "send", AsyncMock()) as dm_owner,
        ):
            await security.on_guild_role_update(before_role, after_role)
            after_role.edit.assert_awaited_once()
            self.assertEqual(
                after_role.edit.await_args.kwargs["permissions"],
                before_role.permissions,
            )
            strip_actor.assert_awaited_once()
            dm_owner.assert_awaited_once()

        # 3. Punishment mode: "strip" falls back to ban on Forbidden; "ban" bans directly
        forbidden = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions"
        )
        role_del_entry = SimpleNamespace(
            id=920,
            action=discord.AuditLogAction.role_delete,
            target=SimpleNamespace(id=102),
            user_id=41,
            created_at=discord.utils.utcnow(),
        )

        async def role_del_logs(
            self_guild: discord.Guild, **kwargs: object
        ) -> AsyncIterator[SimpleNamespace]:
            yield role_del_entry

        with (
            patch.object(discord.Guild, "audit_logs", role_del_logs),
            patch.object(discord.Member, "edit", AsyncMock(side_effect=forbidden)),
            patch.object(discord.Guild, "ban", AsyncMock()) as fallback_ban,
            patch.object(discord.Member, "send", AsyncMock()),
        ):
            await security.on_guild_role_delete(
                SimpleNamespace(id=102, name="Ordinary", guild=guild)
            )
            fallback_ban.assert_awaited_once()

        # /setup punishment toggle switches strip <-> ban
        setup_view = SetupView(
            self.bot, guild_owner.id, await self.bot.db.config(guild.id), 3
        )
        setup_inter = MagicMock(spec=discord.Interaction)
        setup_inter.client = self.bot
        setup_inter.guild = guild
        setup_inter.user = guild_owner
        setup_inter.response.is_done.return_value = False
        setup_inter.response.defer = AsyncMock()
        setup_inter.edit_original_response = AsyncMock()
        await setup_view.update(setup_inter, "punishment", None)
        self.assertEqual(
            (await self.bot.db.config(guild.id)).anti_nuke_punishment, "ban"
        )
        await setup_view.update(setup_inter, "punishment", None)
        self.assertEqual(
            (await self.bot.db.config(guild.id)).anti_nuke_punishment, "strip"
        )

        # 4. Mass Ban/Kick (>=5 in 30s) & member_prune strip actor WITHOUT triggering Auto-Panic;
        #    Verified Bots doing normal kicks/bans are never punished and never lock down the server
        mod_entries: list[SimpleNamespace] = []

        async def mod_logs(
            self_guild: discord.Guild, **kwargs: object
        ) -> AsyncIterator[SimpleNamespace]:
            for e in mod_entries:
                yield e

        verified_bot = MagicMock(spec=discord.Member)
        verified_bot.id = 651095740390834176
        verified_bot.bot = True
        verified_bot.guild = guild
        verified_bot.mention = "<@651095740390834176>"
        verified_bot.top_role = guild.get_role(102)
        verified_bot.roles = [guild.default_role, guild.get_role(102)]
        verified_bot.public_flags = discord.PublicUserFlags._from_value(1 << 16)
        orig_get_member = guild.get_member

        with (
            patch.object(discord.Guild, "audit_logs", mod_logs),
            patch.object(
                discord.Guild,
                "get_member",
                side_effect=lambda uid: (
                    verified_bot if uid == verified_bot.id else orig_get_member(uid)
                ),
            ),
            patch.object(discord.Member, "edit", AsyncMock()) as strip_mod,
            patch.object(security, "panic_change", AsyncMock()) as panic_mod,
            patch.object(discord.Member, "send", AsyncMock()) as dm_owner_mod,
        ):
            # 1st..4th ban/kick by human 41 within 30s do NOT trigger false positive
            for idx in range(4):
                is_ban = idx % 2 == 0
                mod_entries[:] = [
                    SimpleNamespace(
                        id=931 + idx,
                        action=(
                            discord.AuditLogAction.ban
                            if is_ban
                            else discord.AuditLogAction.kick
                        ),
                        target=SimpleNamespace(id=3001 + idx),
                        user_id=41,
                        created_at=discord.utils.utcnow(),
                    )
                ]
                if is_ban:
                    await security.on_member_ban(guild, SimpleNamespace(id=3001 + idx))
                else:
                    await security.on_member_remove(
                        SimpleNamespace(id=3001 + idx, guild=guild)
                    )
            strip_mod.assert_not_awaited()
            panic_mod.assert_not_awaited()

            # 5th action within 30s triggers strip_actor ONLY — NEVER Auto-Panic lockdown
            mod_entries[:] = [
                SimpleNamespace(
                    id=935,
                    action=discord.AuditLogAction.kick,
                    target=SimpleNamespace(id=3005),
                    user_id=41,
                    created_at=discord.utils.utcnow(),
                )
            ]
            await security.on_member_remove(SimpleNamespace(id=3005, guild=guild))
            strip_mod.assert_awaited_once()
            panic_mod.assert_not_awaited()

            # 6th action within cooldown does not spam alerts/punishments again
            mod_entries[:] = [
                SimpleNamespace(
                    id=936,
                    action=discord.AuditLogAction.kick,
                    target=SimpleNamespace(id=3006),
                    user_id=41,
                    created_at=discord.utils.utcnow(),
                )
            ]
            await security.on_member_remove(SimpleNamespace(id=3006, guild=guild))
            strip_mod.assert_awaited_once()
            panic_mod.assert_not_awaited()

            # member_prune triggers strip immediately WITHOUT locking down server
            mod_entries[:] = [
                SimpleNamespace(
                    id=937,
                    action=discord.AuditLogAction.member_prune,
                    target=None,
                    user_id=42,
                    created_at=discord.utils.utcnow(),
                )
            ]
            await security.on_member_remove(SimpleNamespace(id=3007, guild=guild))
            self.assertEqual(strip_mod.await_count, 2)
            panic_mod.assert_not_awaited()

            # Verified Bot (e.g. Security/Captcha bot 651095740390834176) doing 9 kicks in 30s:
            # ZERO punishment, ZERO Panic Mode, ZERO warning spam
            dm_owner_mod.reset_mock()
            for idx in range(9):
                mod_entries[:] = [
                    SimpleNamespace(
                        id=950 + idx,
                        action=discord.AuditLogAction.kick,
                        target=SimpleNamespace(id=4000 + idx),
                        user_id=verified_bot.id,
                        created_at=discord.utils.utcnow(),
                    )
                ]
                await security.on_member_remove(
                    SimpleNamespace(id=4000 + idx, guild=guild)
                )
            self.assertEqual(strip_mod.await_count, 2)
            panic_mod.assert_not_awaited()
            dm_owner_mod.assert_not_awaited()

            # 10th kick by un-whitelisted Verified Bot sends ONE non-destructive warning only
            mod_entries[:] = [
                SimpleNamespace(
                    id=960,
                    action=discord.AuditLogAction.kick,
                    target=SimpleNamespace(id=4010),
                    user_id=verified_bot.id,
                    created_at=discord.utils.utcnow(),
                )
            ]
            await security.on_member_remove(SimpleNamespace(id=4010, guild=guild))
            self.assertEqual(strip_mod.await_count, 2)
            panic_mod.assert_not_awaited()
            dm_owner_mod.assert_awaited_once()

    async def test_retroactive_wave_purge_mention_flood_and_backup_restore(
        self,
    ) -> None:
        import sys

        sec_mod = sys.modules["bot.cogs.security"]
        guild = self.guild
        channel = guild.get_channel(201)
        security = self.bot.get_cog("Security")
        quarantine = self.bot.get_cog("Quarantine")
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_regular = guild.get_member(41)

        non_owner_admin = MagicMock(spec=discord.Member)
        non_owner_admin.id = 88
        non_owner_admin.guild = guild
        non_owner_admin.guild_permissions = discord.Permissions(administrator=True)

        # 1. Retroactive Wave Purge: bans fresh/no-avatar raiders, quarantines >30d+avatar, skips staff
        now_dt = discord.utils.utcnow()
        await self.bot.db.configure(
            guild.id, room=201, quarantine_role=103, staff_roles=[101]
        )

        def _fake_joiner(
            uid: int, age_days: int, *, avatar: object | None, staff_role: bool = False
        ) -> MagicMock:
            m = MagicMock(spec=discord.Member)
            m.id = uid
            m.name = f"user_{uid}"
            m.mention = f"<@{uid}>"
            m.bot = False
            m.guild = guild
            m.avatar = avatar
            m.created_at = now_dt - timedelta(days=age_days)
            m.public_flags = discord.PublicUserFlags._from_value(0)
            role = guild.get_role(101 if staff_role else 102)
            m.roles = [guild.default_role, role]
            m.top_role = role
            m.guild_permissions = discord.Permissions.none()
            return m

        fresh_raider = _fake_joiner(8001, 2, avatar=None)
        older_legit = _fake_joiner(8002, 120, avatar="pic")
        staff_joiner = _fake_joiner(8003, 5, avatar=None, staff_role=True)
        joiner_map = {8001: fresh_raider, 8002: older_legit, 8003: staff_joiner}
        for m in joiner_map.values():
            security.joins.record(
                guild.id, m, burst_window=10, slow_window=120, now=5000.0
            )

        orig_get_member = guild.get_member
        with (
            patch.object(
                discord.Guild,
                "get_member",
                side_effect=lambda uid: joiner_map.get(uid) or orig_get_member(uid),
            ),
            patch.object(discord.Guild, "ban", AsyncMock()) as wave_ban,
            patch.object(quarantine, "open_case", AsyncMock()) as wave_q,
        ):
            banned, q_cnt, skipped = await security._retroactive_wave_purge(
                guild, await self.bot.db.config(guild.id), "raid spike", now=5010.0
            )
            self.assertEqual((banned, q_cnt, skipped), (1, 1, 1))
            self.assertEqual(wave_ban.await_args.args[0].id, 8001)
            self.assertEqual(wave_q.await_args.args[0].id, 8002)

        # 2. Webhook & Mass-Mention Flood Shield (>=3 in 10s deletes msgs + deletes webhook / quarantines user)
        flood_hook = MagicMock()
        flood_hook.id = 99901
        flood_hook.delete = AsyncMock()
        wh_msgs = []
        for idx in range(3):
            msg = MagicMock(spec=discord.Message)
            msg.id = 7000 + idx
            msg.guild = guild
            msg.channel = channel
            msg.webhook_id = 99901
            msg.author = SimpleNamespace(id=99901, bot=True)
            msg.content = "@everyone free nitro"
            msg.mention_everyone = True
            msg.mentions = []
            msg.delete = AsyncMock()
            wh_msgs.append(msg)

        with (
            patch.object(
                discord.TextChannel, "webhooks", AsyncMock(return_value=[flood_hook])
            ),
            patch.object(discord.Member, "send", AsyncMock()),
        ):
            for msg in wh_msgs:
                await security.on_message(msg)
            for msg in wh_msgs:
                msg.delete.assert_awaited_once()
            flood_hook.delete.assert_awaited_once()

        # Non-staff user sending 3 messages with >=5 unique user mentions in 10s -> delete + quarantine
        user_msgs = []
        for idx in range(3):
            msg = MagicMock(spec=discord.Message)
            msg.id = 7100 + idx
            msg.guild = guild
            msg.channel = channel
            msg.webhook_id = None
            msg.author = member_regular
            msg.content = "<@1> <@2> <@3> <@4> <@5>"
            msg.mention_everyone = False
            msg.mentions = [SimpleNamespace(id=i) for i in range(1, 6)]
            msg.delete = AsyncMock()
            user_msgs.append(msg)

        with (
            patch.object(quarantine, "open_case", AsyncMock()) as flood_q,
            patch.object(discord.Member, "send", AsyncMock()),
        ):
            for msg in user_msgs:
                await security.on_message(msg)
            for msg in user_msgs:
                msg.delete.assert_awaited_once()
            flood_q.assert_awaited_once()

        # 3. /backup & /restore (owner-locked + 2-step confirm + skips intact + skips auto-backup in panic)
        def _make_ctx(author: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = author
            ctx.interaction = None
            sent_msg = MagicMock()
            sent_msg.edit = AsyncMock()
            ctx.send = AsyncMock(return_value=sent_msg)
            return ctx

        for denied in (member_regular, non_owner_admin):
            with self.assertRaises(RankDenied):
                await security.backup.callback(security, _make_ctx(denied))
            with self.assertRaises(RankDenied):
                await security.restore.callback(security, _make_ctx(denied))

        # Auto-backup skips when LockdownSnapshot is active
        await self.bot.db.save(LockdownSnapshot(guild.id, incident=55))
        self.assertIsNone(await security.save_guild_backup(guild, automatic=True))
        await self.bot.db.delete(LockdownSnapshot(guild.id, incident=55))

        # Manual /backup persists ServerBackupSnapshot
        backup_ctx = _make_ctx(guild_owner)
        await security.backup.callback(security, backup_ctx)
        saved_snap = await self.bot.db.find(ServerBackupSnapshot, guild.id, 0)
        self.assertIsNotNone(saved_snap)
        self.assertGreaterEqual(len(saved_snap.roles), 3)
        self.assertGreaterEqual(len(saved_snap.channels), 1)

        # Add a synthetic missing role, category & channel to snapshot and run /restore
        saved_snap.roles.append(
            {
                "id": 9991,
                "name": "MissingRole",
                "color": 0x123456,
                "permissions": 0,
                "hoist": False,
                "mentionable": True,
                "position": 9,
            }
        )
        saved_snap.categories.append(
            {"id": 9992, "name": "MissingCat", "position": 0, "overwrites": []}
        )
        saved_snap.channels.append(
            {
                "id": 9993,
                "name": "missing-room",
                "type": "text",
                "topic": "Restored topic",
                "position": 1,
                "category_name": "MissingCat",
                "nsfw": False,
                "slowmode_delay": 0,
                "bitrate": None,
                "user_limit": None,
                "overwrites": [],
            }
        )
        await self.bot.db.save(saved_snap)

        restore_ctx = _make_ctx(guild_owner)
        await security.restore.callback(security, restore_ctx)
        confirm_view = restore_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(confirm_view, sec_mod.RestoreConfirmView)

        # Non-owner clicking confirm is rejected
        bad_inter = MagicMock(spec=discord.Interaction)
        bad_inter.client = self.bot
        bad_inter.guild = guild
        bad_inter.user = non_owner_admin
        with self.assertRaises(RankDenied):
            await confirm_view.confirm_button.callback(bad_inter)

        # Owner clicks confirm -> recreates ONLY missing role, category, and channel
        ok_inter = MagicMock(spec=discord.Interaction)
        ok_inter.client = self.bot
        ok_inter.guild = guild
        ok_inter.user = guild_owner
        ok_inter.response.edit_message = AsyncMock()
        ok_inter.edit_original_response = AsyncMock()

        created_role = SimpleNamespace(id=9991, name="MissingRole")
        created_cat = SimpleNamespace(id=9992, name="MissingCat")
        with (
            patch.object(
                discord.Guild, "create_role", AsyncMock(return_value=created_role)
            ) as mk_role,
            patch.object(
                discord.Guild, "create_category", AsyncMock(return_value=created_cat)
            ) as mk_cat,
            patch.object(discord.Guild, "create_text_channel", AsyncMock()) as mk_text,
            patch("bot.services.backup.asyncio.sleep", AsyncMock()),
        ):
            await confirm_view.confirm_button.callback(ok_inter)
            mk_role.assert_awaited_once()
            self.assertEqual(mk_role.await_args.kwargs["name"], "MissingRole")
            mk_cat.assert_awaited_once()
            self.assertEqual(mk_cat.await_args.kwargs["name"], "MissingCat")
            mk_text.assert_awaited_once()
            self.assertEqual(mk_text.await_args.kwargs["name"], "missing-room")
            self.assertEqual(mk_text.await_args.kwargs["category"], created_cat)
            ok_inter.edit_original_response.assert_awaited_once()

        # 4. /help exposes whitelist subcommands, backup & restore ONLY to Owner Server / Owner BOT
        reg_vis = await help_cog._visible_commands(member_regular)
        adm_vis = await help_cog._visible_commands(non_owner_admin)
        own_vis = await help_cog._visible_commands(guild_owner)
        for cmd_key in (
            "whitelist add",
            "whitelist remove",
            "whitelist list",
            "backup",
            "restore",
        ):
            self.assertNotIn(cmd_key, reg_vis)
            self.assertNotIn(cmd_key, adm_vis)
            self.assertEqual(own_vis[cmd_key].badge, "[Owner Server]")

    async def test_rules_embed_verify_button_and_say_server_thumbnail(self) -> None:
        import re

        guild = self.guild
        channel = guild.get_channel(201)
        admin_cog = self.bot.get_cog("Admin")
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_regular = guild.get_member(41)
        verify_role = guild.get_role(102)

        non_owner_admin = MagicMock(spec=discord.Member)
        non_owner_admin.id = 88
        non_owner_admin.guild = guild
        non_owner_admin.guild_permissions = discord.Permissions(administrator=True)

        def _make_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.channel = channel
            inter.user = user
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock()
            inter.response.send_message = AsyncMock()
            inter.followup.send = AsyncMock()
            return inter

        # 1. /rules strictly denies regular members & non-owner Admins
        for denied in (member_regular, non_owner_admin):
            with self.assertRaises(RankDenied) as err:
                await admin_cog.rules.callback(admin_cog, _make_inter(denied))
            self.assertEqual(err.exception.rank, "Owner Server")

        # Reject @everyone as verify_role & invalid banner URL
        with self.assertRaises(Problem):
            await admin_cog.rules.callback(
                admin_cog, _make_inter(guild_owner), verify_role=guild.default_role
            )
        with self.assertRaises(Problem):
            await admin_cog.rules.callback(
                admin_cog,
                _make_inter(guild_owner),
                banner_url="ftp://bad.example/a.png",
            )

        # 2. /rules posts branded Embed with server avatar thumbnail, banner, footer & verify button
        fake_bot_user = SimpleNamespace(
            id=1,
            display_avatar=SimpleNamespace(url="https://cdn.example.com/bot.png"),
        )
        fake_icon = SimpleNamespace(url="https://cdn.example.com/server-icon.png")
        posted_msg = SimpleNamespace(jump_url="https://discord.com/channels/100/201/55")

        with (
            patch.object(Moonys, "user", property(lambda _: fake_bot_user)),
            patch.object(discord.Guild, "icon", property(lambda _: fake_icon)),
            patch.object(
                discord.TextChannel, "send", AsyncMock(return_value=posted_msg)
            ) as send_mock,
        ):
            owner_inter = _make_inter(guild_owner)
            await admin_cog.rules.callback(
                admin_cog,
                owner_inter,
                channel=channel,
                banner_url="https://cdn.example.com/rules-banner.png",
                verify_role=verify_role,
            )
            kwargs = send_mock.await_args.kwargs
            embed = kwargs["embed"]
            self.assertEqual(
                embed.author.name, f"HỆ THỐNG QUẢN TRỊ {guild.name.upper()}"
            )
            self.assertEqual(embed.title, "📜 NỘI QUY CỘNG ĐỒNG MOONYS")
            self.assertLessEqual(len(embed.description), 4096)
            self.assertIn("https://discord.com/terms", embed.description)
            self.assertIn("https://discord.com/guidelines", embed.description)
            self.assertIn("**5.", embed.description)
            self.assertIn("> ", embed.description)
            self.assertEqual(
                embed.thumbnail.url, "https://cdn.example.com/server-icon.png"
            )
            self.assertEqual(
                embed.image.url, "https://cdn.example.com/rules-banner.png"
            )
            self.assertEqual(
                embed.footer.text,
                f"{guild.name} • Tuân thủ nội quy để giữ môi trường văn minh",
            )
            self.assertEqual(embed.footer.icon_url, "https://cdn.example.com/bot.png")
            self.assertIsNotNone(embed.timestamp)
            self.assertTrue(kwargs["view"].is_persistent())
            self.assertEqual(
                kwargs["view"].children[0].item.custom_id,
                f"rules:agree:{verify_role.id}",
            )
            self.assertTrue(
                owner_inter.followup.send.await_args.kwargs["ephemeral"]
                if owner_inter.followup.send.await_count
                else owner_inter.response.send_message.await_args.kwargs["ephemeral"]
            )

            # /say with use_embed=True sets guild.icon.url as thumbnail automatically
            say_inter = _make_inter(guild_owner)
            say_inter.edit_original_response = AsyncMock()
            say_inter.delete_original_response = AsyncMock()
            with (
                patch.object(admin_cog, "_simulate_typing", AsyncMock()),
                patch("bot.cogs.admin.asyncio.sleep", AsyncMock()),
            ):
                await admin_cog.say.callback(
                    admin_cog,
                    say_inter,
                    "Thông báo mới",
                    channel=channel,
                    use_embed=True,
                    title="Tin tức",
                )
            say_embed = send_mock.await_args.kwargs["embed"]
            self.assertEqual(
                say_embed.thumbnail.url, "https://cdn.example.com/server-icon.png"
            )

        # Fallback thumbnail to bot avatar when server has no icon
        with (
            patch.object(Moonys, "user", property(lambda _: fake_bot_user)),
            patch.object(discord.Guild, "icon", property(lambda _: None)),
            patch.object(
                discord.TextChannel, "send", AsyncMock(return_value=posted_msg)
            ) as send_fallback,
        ):
            await admin_cog.rules.callback(admin_cog, _make_inter(guild_owner))
            fb_embed = send_fallback.await_args.kwargs["embed"]
            self.assertEqual(fb_embed.thumbnail.url, "https://cdn.example.com/bot.png")
            self.assertNotIn("view", send_fallback.await_args.kwargs)

        # 3. Persistent RulesAgreeButton grants role on first click & detects already-verified
        m = re.fullmatch(
            RulesAgreeButton.__discord_ui_compiled_template__, "rules:agree:102"
        )
        self.assertIsNotNone(m)
        rebuilt = await RulesAgreeButton.from_custom_id(MagicMock(), MagicMock(), m)
        self.assertEqual(rebuilt.role_id, 102)

        fresh_member = MagicMock(spec=discord.Member)
        fresh_member.id = 4100
        fresh_member.guild = guild
        fresh_member.roles = [guild.default_role]
        fresh_member.add_roles = AsyncMock()
        click_inter = _make_inter(fresh_member)
        click_inter.response.is_done.return_value = True
        await admin_cog.handle_rules_agree(click_inter, guild, 102)
        fresh_member.add_roles.assert_awaited_once()
        self.assertEqual(fresh_member.add_roles.await_args.args[0], verify_role)
        self.assertEqual(
            click_inter.followup.send.await_args.kwargs["embed"].title,
            "✅ Xác minh thành công",
        )

        # Second click when member already has verify_role -> no duplicate add_roles call
        fresh_member.roles = [guild.default_role, verify_role]
        click_inter2 = _make_inter(fresh_member)
        click_inter2.response.is_done.return_value = True
        await admin_cog.handle_rules_agree(click_inter2, guild, 102)
        fresh_member.add_roles.assert_awaited_once()
        self.assertEqual(
            click_inter2.followup.send.await_args.kwargs["embed"].title,
            "Bạn đã xác minh rồi",
        )

        # 4. /help lists /rules under [Owner Server] ONLY for Owner Server / Owner BOT
        self.assertNotIn("rules", await help_cog._visible_commands(member_regular))
        self.assertNotIn("rules", await help_cog._visible_commands(non_owner_admin))
        self.assertEqual(
            (await help_cog._visible_commands(guild_owner))["rules"].badge,
            "[Owner Server]",
        )

    async def test_embed_builder_v2_modals_presets_publish_cancel_and_locks(
        self,
    ) -> None:
        guild = self.guild
        channel = guild.get_channel(201)
        admin_cog = self.bot.get_cog("Admin")
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_regular = guild.get_member(41)

        non_owner_admin = MagicMock(spec=discord.Member)
        non_owner_admin.id = 88
        non_owner_admin.guild = guild
        non_owner_admin.guild_permissions = discord.Permissions(administrator=True)

        self.bot.settings = Settings(
            "offline", "!", "", "test", Path(":memory:"), None, owner_id=777
        )
        other_owner = MagicMock(spec=discord.Member)
        other_owner.id = 777
        other_owner.guild = guild
        other_owner.guild_permissions = discord.Permissions.none()

        def _make_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.channel = channel
            inter.user = user
            inter.message = MagicMock()
            inter.message.edit = AsyncMock()
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock()
            inter.response.send_modal = AsyncMock()
            inter.edit_original_response = AsyncMock(return_value=inter.message)
            return inter

        # 1. /embed strictly denies regular members & non-owner Admins
        for denied in (member_regular, non_owner_admin):
            with self.assertRaises(RankDenied) as err:
                await admin_cog.embed_builder.callback(admin_cog, _make_inter(denied))
            self.assertEqual(err.exception.rank, "Owner Server")

        # 2. Owner Server opens initial Components V2 builder with guide & 5 Select options
        open_inter = _make_inter(guild_owner)
        await admin_cog.embed_builder.callback(admin_cog, open_inter, channel=channel)
        self.assertTrue(open_inter.response.defer.await_args.kwargs["ephemeral"])
        builder = open_inter.edit_original_response.await_args.kwargs["view"]
        self.assertIsInstance(builder, EmbedBuilderView)
        self.assertLessEqual(builder.total_children_count, 40)
        payload = builder.to_components()
        self.assertEqual(payload[0]["type"], discord.ComponentType.container.value)
        self.assertIn("Chỉnh sửa Embed của bạn", payload[0]["components"][0]["content"])
        self.assertEqual(
            [opt.value for opt in builder.select.options],
            ["content", "meta", "media", "fields", "preset_rules"],
        )

        # Another user (even Owner BOT who didn't open it) cannot interact with this session
        with self.assertRaises(Problem):
            await builder.authorize(_make_inter(other_owner))

        # Cannot publish while Title & Description are both empty
        with self.assertRaises(Problem):
            await builder.publish(_make_inter(guild_owner))

        # 3. Modals: Content, Author/Footer ('server' shortcut), Media (GIF + hex), Fields
        fake_bot_user = SimpleNamespace(
            id=1,
            display_avatar=SimpleNamespace(url="https://cdn.example.com/bot.png"),
        )
        fake_icon = SimpleNamespace(url="https://cdn.example.com/server-icon.png")

        with (
            patch.object(Moonys, "user", property(lambda _: fake_bot_user)),
            patch.object(discord.Guild, "icon", property(lambda _: fake_icon)),
        ):
            # Modal 1: Title, Description & Outside Content
            c_inter = _make_inter(guild_owner)
            await builder.handle_select(c_inter, "content")
            c_modal = c_inter.response.send_modal.await_args.args[0]
            self.assertIsInstance(c_modal, EmbedContentModal)
            c_modal.title_input._value = "Thông báo Sự kiện"
            c_modal.desc_input._value = "Nội dung chi tiết sự kiện tháng 11."
            c_modal.outside_input._value = "✨ Sự kiện mới!"
            prev_builder = builder
            sub_c = _make_inter(guild_owner)
            await c_modal.on_submit(sub_c)
            builder = sub_c.edit_original_response.await_args.kwargs["view"]
            self.assertTrue(prev_builder.is_finished())
            self.assertFalse(builder.draft.is_untouched)

            # Modal 2: Author & Footer with 'server' shortcut
            m_inter = _make_inter(guild_owner)
            await builder.handle_select(m_inter, "meta")
            m_modal = m_inter.response.send_modal.await_args.args[0]
            self.assertIsInstance(m_modal, EmbedMetaModal)
            m_modal.author_name._value = "BAN QUẢN TRỊ"
            m_modal.author_icon._value = "server"
            m_modal.footer_text._value = "Moonys Event"
            m_modal.footer_icon._value = "server"
            sub_m = _make_inter(guild_owner)
            await m_modal.on_submit(sub_m)
            builder = sub_m.edit_original_response.await_args.kwargs["view"]
            self.assertEqual(
                builder.draft.author_icon_url, "https://cdn.example.com/server-icon.png"
            )
            self.assertEqual(
                builder.draft.footer_icon_url, "https://cdn.example.com/server-icon.png"
            )

            # Modal 3: Thumbnail ('server'), Banner GIF & Hex Color
            med_inter = _make_inter(guild_owner)
            await builder.handle_select(med_inter, "media")
            med_modal = med_inter.response.send_modal.await_args.args[0]
            self.assertIsInstance(med_modal, EmbedMediaModal)
            med_modal.thumbnail_input._value = "server"
            med_modal.banner_input._value = "https://cdn.example.com/event.gif"
            med_modal.color_input._value = "#C8B6FF"
            sub_med = _make_inter(guild_owner)
            await med_modal.on_submit(sub_med)
            builder = sub_med.edit_original_response.await_args.kwargs["view"]
            self.assertLessEqual(builder.total_children_count, 40)
            med_payload = builder.to_components()[0]
            self.assertEqual(med_payload["accent_color"], 0xC8B6FF)
            child_types = [c["type"] for c in med_payload["components"]]
            self.assertIn(discord.ComponentType.section.value, child_types)
            self.assertIn(discord.ComponentType.media_gallery.value, child_types)

            # Modal 4: Add field, edit existing field by name, then clear fields
            fld_inter = _make_inter(guild_owner)
            await builder.handle_select(fld_inter, "fields")
            fld_modal = fld_inter.response.send_modal.await_args.args[0]
            self.assertIsInstance(fld_modal, EmbedFieldModal)
            fld_modal.field_name._value = "Thời gian"
            fld_modal.field_value._value = "20:00 tối nay"
            fld_modal.field_inline._value = "true"
            sub_f1 = _make_inter(guild_owner)
            await fld_modal.on_submit(sub_f1)
            builder = sub_f1.edit_original_response.await_args.kwargs["view"]
            self.assertEqual(len(builder.draft.fields), 1)
            self.assertTrue(builder.draft.fields[0].inline)

            # Update existing field with same name
            fld_modal2 = EmbedFieldModal(builder, "vi")
            fld_modal2.field_name._value = "Thời gian"
            fld_modal2.field_value._value = "21:00 tối nay"
            fld_modal2.field_inline._value = "false"
            sub_f2 = _make_inter(guild_owner)
            await fld_modal2.on_submit(sub_f2)
            builder = sub_f2.edit_original_response.await_args.kwargs["view"]
            self.assertEqual(len(builder.draft.fields), 1)
            self.assertEqual(builder.draft.fields[0].value, "21:00 tối nay")

            # Publish finished Embed to target channel
            posted = SimpleNamespace(jump_url="https://discord.com/channels/100/201/88")
            with patch.object(
                discord.TextChannel, "send", AsyncMock(return_value=posted)
            ) as send_pub:
                pub_inter = _make_inter(guild_owner)
                await builder.publish(pub_inter)
                pub_kwargs = send_pub.await_args.kwargs
                self.assertEqual(pub_kwargs["content"], "✨ Sự kiện mới!")
                pub_embed = pub_kwargs["embed"]
                self.assertEqual(pub_embed.title, "Thông báo Sự kiện")
                self.assertEqual(pub_embed.color, discord.Color(0xC8B6FF))
                self.assertEqual(
                    pub_embed.thumbnail.url, "https://cdn.example.com/server-icon.png"
                )
                self.assertEqual(
                    pub_embed.image.url, "https://cdn.example.com/event.gif"
                )
                self.assertEqual(len(pub_embed.fields), 1)
                done_view = pub_inter.edit_original_response.await_args.kwargs["view"]
                self.assertIn(
                    "Đã gửi Embed thành công",
                    done_view.to_components()[0]["components"][0]["content"],
                )

            # 4. Preset Loader ('preset_rules'), Field clear ('xóa') + Cancel flow
            builder2 = EmbedBuilderView(
                self.bot, guild, guild_owner.id, channel, lang="vi"
            )
            preset_inter = _make_inter(guild_owner)
            await builder2.handle_select(preset_inter, "preset_rules")
            builder2 = preset_inter.edit_original_response.await_args.kwargs["view"]
            self.assertEqual(builder2.draft.title, "📜 NỘI QUY CỘNG ĐỒNG MOONYS")
            self.assertEqual(
                builder2.draft.thumbnail_url, "https://cdn.example.com/server-icon.png"
            )
            self.assertLessEqual(builder2.total_children_count, 40)

            add_modal = EmbedFieldModal(builder2, "vi")
            add_modal.field_name._value = "Ghi chú"
            add_modal.field_value._value = "Tạm thời"
            add_sub = _make_inter(guild_owner)
            await add_modal.on_submit(add_sub)
            builder2 = add_sub.edit_original_response.await_args.kwargs["view"]
            self.assertEqual(len(builder2.draft.fields), 1)

            clear_modal = EmbedFieldModal(builder2, "vi")
            clear_modal.clear_input._value = "xóa"
            clear_sub = _make_inter(guild_owner)
            await clear_modal.on_submit(clear_sub)
            builder2 = clear_sub.edit_original_response.await_args.kwargs["view"]
            self.assertEqual(len(builder2.draft.fields), 0)

            cancel_inter = _make_inter(guild_owner)
            await builder2.cancel(cancel_inter)
            cancelled_view = cancel_inter.edit_original_response.await_args.kwargs[
                "view"
            ]
            self.assertIn(
                "Đã hủy thiết lập Embed",
                cancelled_view.to_components()[0]["components"][0]["content"],
            )

        # 5. /help lists /embed under [Owner Server] ONLY for Owner Server / Owner BOT
        self.assertNotIn("embed", await help_cog._visible_commands(member_regular))
        self.assertNotIn("embed", await help_cog._visible_commands(non_owner_admin))
        self.assertEqual(
            (await help_cog._visible_commands(guild_owner))["embed"].badge,
            "[Owner Server]",
        )

    async def test_guild_locked_slash_sync_and_owner_sync_command(self) -> None:
        guild = self.guild
        owner_cog = self.bot.get_cog("Owner")
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_regular = guild.get_member(41)

        self.bot.settings = Settings(
            "offline", "!", "", "test", Path(":memory:"), None, owner_id=777
        )
        bot_owner = MagicMock(spec=discord.Member)
        bot_owner.id = 777
        bot_owner.guild = guild
        bot_owner.guild_permissions = discord.Permissions.none()

        # 1. Default target guild is 1363104385135153192 and in-memory tree stays intact
        self.assertEqual(DEFAULT_TARGET_GUILD_ID, 1363104385135153192)
        self.assertEqual(self.bot.settings.target_guild_id, 1363104385135153192)
        self.assertEqual(len(self.bot.tree.get_commands()), 68)
        self.assertEqual(
            len(
                self.bot.tree.get_commands(
                    guild=discord.Object(id=DEFAULT_TARGET_GUILD_ID)
                )
            ),
            68,
        )

        # 2. sync_target_guild copies global -> guild, syncs guild, clears global via HTTP without wiping self.tree
        fake_synced = [
            SimpleNamespace(name=c.name) for c in self.bot.tree.get_commands()
        ]
        with (
            patch.object(Moonys, "application_id", property(lambda _: 999888777)),
            patch.object(
                self.bot.tree, "sync", AsyncMock(return_value=fake_synced)
            ) as mock_sync,
            patch.object(
                self.bot.http, "bulk_upsert_global_commands", AsyncMock(return_value=[])
            ) as mock_clear_global,
        ):
            target_id, synced = await self.bot.sync_target_guild()
            self.assertEqual(target_id, 1363104385135153192)
            self.assertEqual(len(synced), 68)
            mock_sync.assert_awaited_once_with(
                guild=discord.Object(id=1363104385135153192)
            )
            mock_clear_global.assert_awaited_once_with(999888777, [])
            # In-memory global command tree MUST NOT be wiped
            self.assertEqual(len(self.bot.tree.get_commands()), 68)

        # 3. /sync & !sync reject regular members and Guild Owners (Owner BOT only)
        def _make_ctx(author: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = author
            ctx.interaction = None
            ctx.send = AsyncMock()
            return ctx

        for denied in (member_regular, guild_owner):
            with self.assertRaises(RankDenied) as err:
                await owner_cog.sync.callback(owner_cog, _make_ctx(denied))
            self.assertEqual(err.exception.rank, "Owner BOT")

        # 4. Owner BOT runs /sync -> syncs guild 1363104385135153192, clears global via HTTP, replies with Vietnamese Embed
        with (
            patch.object(Moonys, "application_id", property(lambda _: 999888777)),
            patch.object(
                self.bot.tree, "sync", AsyncMock(return_value=fake_synced)
            ) as mock_sync,
            patch.object(
                self.bot.http, "bulk_upsert_global_commands", AsyncMock(return_value=[])
            ) as mock_clear_global,
        ):
            ok_ctx = _make_ctx(bot_owner)
            await owner_cog.sync.callback(owner_cog, ok_ctx)
            mock_sync.assert_awaited_once_with(
                guild=discord.Object(id=1363104385135153192)
            )
            mock_clear_global.assert_awaited_once_with(999888777, [])
            embed = ok_ctx.send.await_args.kwargs["embed"]
            self.assertIn("Đã đồng bộ lệnh Slash thành công", embed.title)
            self.assertIn("68", embed.description)
            self.assertIn("1363104385135153192", embed.description)
            self.assertEqual(len(self.bot.tree.get_commands()), 68)

        # 5. /help displays sync under [Owner BOT] only for Owner BOT
        self.assertNotIn("sync", await help_cog._visible_commands(guild_owner))
        self.assertEqual(
            (await help_cog._visible_commands(bot_owner))["sync"].badge,
            "[Owner BOT]",
        )

    async def test_event_manager_permissions_commands_giveaway_and_help(self) -> None:
        guild = self.guild
        channel = guild.get_channel(201)
        gw_cog = self.bot.get_cog("Giveaway")
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_user = guild.get_member(41)
        member_role = guild.get_member(42)  # has role 102 (Ordinary)
        role_ordinary = guild.get_role(102)
        role_everyone = guild.default_role
        bot_member = guild.get_member(500)

        non_owner_admin = MagicMock(spec=discord.Member)
        non_owner_admin.id = 88
        non_owner_admin.guild = guild
        non_owner_admin.roles = [role_everyone]
        non_owner_admin.guild_permissions = discord.Permissions(administrator=True)

        def _make_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.channel = channel
            inter.user = user
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock()
            inter.response.send_message = AsyncMock()
            inter.followup.send = AsyncMock()
            return inter

        def _make_ctx(user: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.channel = channel
            ctx.author = user
            ctx.interaction = None
            ctx.send = AsyncMock()
            return ctx

        # 1. Management commands strictly locked to Owner Server / Owner BOT
        for denied in (member_user, non_owner_admin):
            with self.assertRaises(RankDenied) as err:
                await gw_cog.add_event_manager.callback(
                    gw_cog, _make_inter(denied), role=role_ordinary, user=None
                )
            self.assertEqual(err.exception.rank, "Owner Server")
            with self.assertRaises(RankDenied):
                await gw_cog.remove_event_manager.callback(
                    gw_cog, _make_inter(denied), role=role_ordinary, user=None
                )
            with self.assertRaises(RankDenied):
                await gw_cog.event_managers.callback(gw_cog, _make_inter(denied))

        # Validation: empty target, @everyone role, and bot user rejected
        with self.assertRaises(Problem):
            await gw_cog.add_event_manager.callback(
                gw_cog, _make_inter(guild_owner), role=None, user=None
            )
        with self.assertRaises(Problem):
            await gw_cog.add_event_manager.callback(
                gw_cog, _make_inter(guild_owner), role=role_everyone, user=None
            )
        with self.assertRaises(Problem):
            await gw_cog.add_event_manager.callback(
                gw_cog, _make_inter(guild_owner), role=None, user=bot_member
            )

        # 2. Unauthorized member denied with RankDenied("Event Manager") -> Vietnamese WARN Embed
        denied_ctx = _make_ctx(member_user)
        with self.assertRaises(RankDenied) as em_err:
            await gw_cog.glist.callback(gw_cog, denied_ctx)
        self.assertEqual(em_err.exception.rank, "Event Manager")
        await failure(denied_ctx, em_err.exception)
        warn_embed = denied_ctx.send.await_args.kwargs["embed"]
        self.assertEqual(warn_embed.color.value, 0xD89A32)  # Tone.WARN
        self.assertIn("Event Manager", warn_embed.description)
        self.assertIn("Owner Server", warn_embed.description)

        # 3. Owner Server grants Role (102) & User (41) via /add-event-manager
        add_inter = _make_inter(guild_owner)
        add_inter.response.is_done.return_value = True
        await gw_cog.add_event_manager.callback(
            gw_cog, add_inter, role=role_ordinary, user=member_user
        )
        cfg = await self.bot.db.config(guild.id)
        self.assertEqual(cfg.event_manager_role_ids, [102])
        self.assertEqual(cfg.event_manager_user_ids, [41])
        add_embed = add_inter.followup.send.await_args.kwargs["embed"]
        self.assertIn("Event Manager", add_embed.title)

        # /event-managers displays both roles & users in Brand Embed
        list_em_inter = _make_inter(guild_owner)
        await gw_cog.event_managers.callback(gw_cog, list_em_inter)
        em_embed = list_em_inter.response.send_message.await_args.kwargs["embed"]
        self.assertIn("<@&102>", em_embed.description)
        self.assertIn("<@41>", em_embed.description)

        # 4. Event Manager by user ID (41) AND by role ID (42) can run /gcreate, /glist & /gconfig
        posted = MagicMock()
        posted.id = 99555
        posted.edit = AsyncMock()
        posted.delete = AsyncMock()
        posted.add_reaction = AsyncMock()
        with patch.object(discord.TextChannel, "send", AsyncMock(return_value=posted)):
            await gw_cog.gcreate.callback(
                gw_cog, _make_ctx(member_role), "Role EM Prize", "10m"
            )
        self.assertIsNotNone(await self.bot.db.find(GiveawayData, guild.id, 99555))

        glist_ctx = _make_ctx(member_user)
        await gw_cog.glist.callback(gw_cog, glist_ctx)
        self.assertIn(
            "Role EM Prize", glist_ctx.send.await_args.kwargs["embed"].description
        )

        gconfig_ctx = _make_ctx(member_user)
        await gw_cog.gconfig.callback(gw_cog, gconfig_ctx)
        em_panel = gconfig_ctx.send.await_args.kwargs["view"]
        self.assertTrue(await em_panel.interaction_check(_make_inter(member_user)))
        self.assertTrue(await em_panel.interaction_check(_make_inter(member_role)))

        # 5. /help displays [Event Manager] badge for gcreate/gend/greroll/glist/gconfig and [Owner Server] for add/remove/list
        vis_em = await help_cog._visible_commands(member_role)
        for cmd_name in ("gcreate", "gend", "greroll", "glist", "gconfig"):
            self.assertIn(cmd_name, vis_em)
            self.assertEqual(vis_em[cmd_name].badge, "[Event Manager]")
        for owner_cmd in (
            "add-event-manager",
            "remove-event-manager",
            "event-managers",
        ):
            self.assertNotIn(owner_cmd, vis_em)

        vis_owner = await help_cog._visible_commands(guild_owner)
        self.assertEqual(vis_owner["gconfig"].badge, "[Event Manager]")
        for owner_cmd in (
            "add-event-manager",
            "remove-event-manager",
            "event-managers",
        ):
            self.assertEqual(vis_owner[owner_cmd].badge, "[Owner Server]")

        # 6. /remove-event-manager revokes access cleanly (including /gconfig)
        rem_inter = _make_inter(guild_owner)
        rem_inter.response.is_done.return_value = True
        await gw_cog.remove_event_manager.callback(
            gw_cog, rem_inter, role=role_ordinary, user=member_user
        )
        cfg_after = await self.bot.db.config(guild.id)
        self.assertEqual(cfg_after.event_manager_role_ids, [])
        self.assertEqual(cfg_after.event_manager_user_ids, [])
        with self.assertRaises(RankDenied):
            await gw_cog.glist.callback(gw_cog, _make_ctx(member_role))
        with self.assertRaises(RankDenied):
            await gw_cog.gconfig.callback(gw_cog, _make_ctx(member_user))
        with self.assertRaises(RankDenied):
            await gw_cog.glist.callback(gw_cog, _make_ctx(member_user))

    async def test_prefix_m_default_strips_legacy_m_question_and_help_lookup(
        self,
    ) -> None:
        import os

        with (
            patch("bot.config.load_dotenv"),
            patch.dict(os.environ, {"DISCORD_TOKEN": "tok"}, clear=True),
        ):
            self.assertEqual(Settings.load().prefix, "m!")
        with (
            patch("bot.config.load_dotenv"),
            patch.dict(
                os.environ,
                {"DISCORD_TOKEN": "tok", "COMMAND_PREFIX": "m?"},
                clear=True,
            ),
        ):
            self.assertEqual(Settings.load().prefix, "m!")

        m_bot = Moonys(Settings("offline", "m!", "", "test", Path(":memory:"), None))
        await m_bot.__aenter__()
        self.addAsyncCleanup(m_bot.__aexit__, None, None, None)
        with patch.object(m_bot.tree, "sync", AsyncMock(return_value=[])):
            await m_bot.setup_hook()
        m_bot._connection.user = discord.ClientUser(
            state=m_bot._connection, data=user_data(500)
        )

        def _msg(content: str) -> MagicMock:
            msg = MagicMock(spec=discord.Message)
            msg.content = content
            msg.author = self.guild.get_member(41)
            msg.guild = self.guild
            msg.channel = self.guild.get_channel(201)
            return msg

        # Dual prefix: both configured m! and compact m shorthand + mentions work case-insensitively
        for text, expected_cmd in (
            ("mh", "help"),
            ("MH", "help"),
            ("m!h", "help"),
            ("msi", "serverinfo"),
            ("m!si", "serverinfo"),
            ("mb", "bal"),
            ("m!b", "bal"),
            ("md", "daily"),
            ("M daily", "daily"),
            ("mw", "work"),
            ("mhu", "hunt"),
            ("ms", "shop"),
            ("mmua ring", "buy"),
            ("mcuop @a", "rob"),
            ("mcf 50", "coinflip"),
            ("mcuoi @a", "marry"),
            ("mlv", "love"),
            ("mcb deposit 10", "couple-bank"),
            ("mnha", "home"),
            ("mlb", "leaderboard"),
            ("mnoi hi", "say"),
            ("<@500> si", "serverinfo"),
        ):
            ctx = await m_bot.get_context(_msg(text))
            self.assertIsNotNone(ctx.command, text)
            self.assertEqual(ctx.command.name, expected_cmd, text)

        # Normal Vietnamese words starting with 'm' and legacy 'm?' never trigger commands
        for ignored_text in (
            "m?daily",
            "m?h",
            "mình",
            "mua",
            "mấy giờ",
            "mọi người ơi",
        ):
            ctx = await m_bot.get_context(_msg(ignored_text))
            self.assertIsNone(ctx.command, ignored_text)

        # Global on_command_error suppresses CommandNotFound silently
        err_ctx = MagicMock(spec=commands.Context)
        err_ctx.send = AsyncMock()
        await m_bot.on_command_error(err_ctx, commands.CommandNotFound("mình"))
        err_ctx.send.assert_not_awaited()

        # /help resolves full name, prefix+alias, and compact shorthand cleanly
        help_cog = m_bot.get_cog("Help")
        for query, expected in (
            ("marry", "/marry"),
            ("m marry", "/marry"),
            ("mh", "/help"),
            ("m!si", "/serverinfo"),
            ("msi", "/serverinfo"),
            ("mb", "/bal"),
            ("mdaily", "/daily"),
        ):
            h_ctx = MagicMock(spec=commands.Context)
            h_ctx.guild = self.guild
            h_ctx.author = self.guild.get_member(41)
            h_ctx.channel = self.guild.get_channel(201)
            h_ctx.interaction = None
            h_ctx.send = AsyncMock()
            await help_cog.help_command.callback(help_cog, h_ctx, query)
            embed = h_ctx.send.await_args.kwargs["embed"]
            self.assertIn(expected, embed.title)

    async def test_serverinfo_embed_and_compact_shortcuts_in_help(self) -> None:
        guild = self.guild
        channel = guild.get_channel(201)
        util_cog = self.bot.get_cog("Utility")
        help_cog = self.bot.get_cog("Help")
        member = guild.get_member(41)

        fake_icon = SimpleNamespace(url="https://cdn.example.com/guild-icon.png")
        fake_banner = SimpleNamespace(url="https://cdn.example.com/guild-banner.png")

        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = guild
        ctx.channel = channel
        ctx.author = member
        ctx.interaction = None
        ctx.send = AsyncMock()

        with (
            patch.object(discord.Guild, "icon", property(lambda _: fake_icon)),
            patch.object(discord.Guild, "banner", property(lambda _: fake_banner)),
        ):
            await util_cog.serverinfo.callback(util_cog, ctx)
            embed = ctx.send.await_args.kwargs["embed"]
            self.assertEqual(embed.author.name, guild.name)
            self.assertEqual(embed.author.icon_url, fake_icon.url)
            self.assertEqual(embed.title, "📊 THÔNG TIN MÁY CHỦ")
            self.assertEqual(embed.thumbnail.url, fake_icon.url)
            self.assertEqual(embed.image.url, fake_banner.url)
            self.assertEqual(len(embed.fields), 8)
            field_map = {f.name: f.value for f in embed.fields}
            self.assertIn("<@99>", field_map["👑 Chủ sở hữu"])
            self.assertEqual(field_map["🆔 ID Máy chủ"], f"`{guild.id}`")
            self.assertIn("Con người: **3**", field_map["👥 Thành viên (4)"])
            self.assertIn("Bot: **1**", field_map["👥 Thành viên (4)"])
            self.assertIn("Kênh chữ: **1**", field_map["💬 Kênh (1)"])
            self.assertIn("4** vai trò", field_map["🎭 Vai trò & Emoji"])
            self.assertIn("Cấp 0", field_map["🚀 Cấp độ Boost"])
            self.assertIn("Đang tắt", field_map["🛡️ Bảo mật Moonys"])
            self.assertIn(member.display_name, embed.footer.text)
            self.assertIsNotNone(embed.timestamp)

            # Active Panic Mode reflected in Moonys Security field
            await self.bot.db.save(LockdownSnapshot(guild.id))
            ctx2 = MagicMock(spec=commands.Context)
            ctx2.bot = self.bot
            ctx2.guild = guild
            ctx2.channel = channel
            ctx2.author = member
            ctx2.interaction = None
            ctx2.send = AsyncMock()
            await util_cog.serverinfo.callback(util_cog, ctx2)
            embed2 = ctx2.send.await_args.kwargs["embed"]
            sec_val = next(f.value for f in embed2.fields if "Bảo mật" in f.name)
            self.assertIn("Đang bật", sec_val)

        # /help Utility & Economy categories display compact shortcuts (`msi`, `mb`, `md`, `mcf`)
        h_ctx = MagicMock(spec=commands.Context)
        h_ctx.guild = guild
        h_ctx.author = member
        h_ctx.channel = channel
        h_ctx.interaction = None
        h_msg = MagicMock(spec=discord.Message)
        h_msg.edit = AsyncMock()
        h_ctx.send = AsyncMock(return_value=h_msg)
        await help_cog.help_command.callback(help_cog, h_ctx, None)
        h_view = h_ctx.send.await_args.kwargs["view"]
        h_select = h_view.children[0]

        inter = MagicMock(spec=discord.Interaction)
        inter.user = member
        inter.message = h_view.message
        inter.response.edit_message = AsyncMock()
        h_select._values = ["utility"]
        await h_select.callback(inter)
        util_embed = inter.response.edit_message.await_args.kwargs["embed"]
        self.assertIn("`/serverinfo`", util_embed.description)
        self.assertIn("`msi`", util_embed.description)

        h_select._values = ["economy"]
        await h_select.callback(inter)
        econ_embed = inter.response.edit_message.await_args.kwargs["embed"]
        self.assertIn("`mb`", econ_embed.description)
        self.assertIn("`md`", econ_embed.description)
        self.assertIn("`mcf`", econ_embed.description)

    async def test_addrole_command_permissions_validation_and_audit_log(self) -> None:
        guild = self.guild
        channel = guild.get_channel(201)
        admin_cog = self.bot.get_cog("Admin")
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_target = guild.get_member(41)  # has role 102 (Ordinary)
        role_staff = guild.get_role(101)
        role_ordinary = guild.get_role(102)
        role_bot_top = guild.get_role(109)
        role_everyone = guild.default_role

        non_owner_admin = MagicMock(spec=discord.Member)
        non_owner_admin.id = 88
        non_owner_admin.guild = guild
        non_owner_admin.roles = [role_everyone]
        non_owner_admin.guild_permissions = discord.Permissions(administrator=True)

        def _make_ctx(author: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.channel = channel
            ctx.author = author
            ctx.interaction = None
            ctx.send = AsyncMock()
            return ctx

        # 1. Regular member & non-owner Admin rejected (Owner Server / Owner BOT only)
        for denied in (member_target, non_owner_admin):
            with self.assertRaises(RankDenied) as err:
                await admin_cog.addrole.callback(
                    admin_cog, _make_ctx(denied), member_target, role_staff
                )
            self.assertEqual(err.exception.rank, "Owner Server")

        # 2. Validation rejects @everyone, managed role, and non-assignable role
        with self.assertRaises(Problem):
            await admin_cog.addrole.callback(
                admin_cog, _make_ctx(guild_owner), member_target, role_everyone
            )
        managed_role = MagicMock(spec=discord.Role)
        managed_role.is_default.return_value = False
        managed_role.managed = True
        with self.assertRaises(Problem):
            await admin_cog.addrole.callback(
                admin_cog, _make_ctx(guild_owner), member_target, managed_role
            )
        with self.assertRaises(Problem):
            await admin_cog.addrole.callback(
                admin_cog, _make_ctx(guild_owner), member_target, role_bot_top
            )

        # 3. Already-owned role returns clean Brand notice without calling add_roles
        already_ctx = _make_ctx(guild_owner)
        with (
            patch.object(discord.Role, "is_assignable", return_value=True),
            patch.object(discord.Member, "add_roles", AsyncMock()) as mock_add,
        ):
            await admin_cog.addrole.callback(
                admin_cog, already_ctx, member_target, role_ordinary
            )
            mock_add.assert_not_awaited()
            already_embed = already_ctx.send.await_args.kwargs["embed"]
            self.assertIn("đã có role", already_embed.title.lower())

        # 4. Owner Server grants role cleanly with reason & writes audit log channel
        await self.bot.db.configure(guild.id, logs=201)
        ok_ctx = _make_ctx(guild_owner)
        with (
            patch.object(discord.Role, "is_assignable", return_value=True),
            patch.object(discord.Member, "add_roles", AsyncMock()) as mock_add,
            patch.object(discord.TextChannel, "send", AsyncMock()) as mock_log_send,
        ):
            await admin_cog.addrole.callback(
                admin_cog, ok_ctx, member_target, role_staff, reason="Thăng cấp Staff"
            )
            mock_add.assert_awaited_once()
            self.assertEqual(mock_add.await_args.args[0], role_staff)
            self.assertIn("Thăng cấp Staff", mock_add.await_args.kwargs["reason"])
            mock_log_send.assert_awaited_once()
            done_embed = ok_ctx.send.await_args.kwargs["embed"]
            self.assertIn("Đã cấp role thành công", done_embed.title)
            self.assertIn(role_staff.mention, done_embed.description)
            self.assertIn("Thăng cấp Staff", done_embed.description)

        # 5. /help displays addrole under [Owner Server] only for Owner Server / Owner BOT
        self.assertNotIn("addrole", await help_cog._visible_commands(member_target))
        self.assertNotIn("addrole", await help_cog._visible_commands(non_owner_admin))
        self.assertEqual(
            (await help_cog._visible_commands(guild_owner))["addrole"].badge,
            "[Owner Server]",
        )

    async def test_dual_channel_greeter_v2_templates_events_and_setup_shortcut(
        self,
    ) -> None:
        from bot.database.models import GreeterConfig
        from bot.ui.greeter_v2 import (
            GreeterActionButton,
            GreeterChannelSelect,
            GreeterContentModal,
            GreeterFooterModal,
            GreeterPanelView,
            GreeterRoleSelect,
            GreeterTabSelect,
        )
        from bot.utils.greeter_helper import (
            build_greeter_payload,
            parse_color_and_thumbnail,
            render_greeter_text,
        )

        guild = self.guild
        for cid, cname in ((202, "sanh-chinh"), (203, "goodbye")):
            guild._add_channel(
                discord.TextChannel(
                    state=self.bot._connection,
                    guild=guild,
                    data={
                        "id": str(cid),
                        "type": 0,
                        "name": cname,
                        "position": cid - 200,
                        "permission_overwrites": [],
                    },
                )
            )
        greeter_cog = self.bot.get_cog("Greeter")
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_target = guild.get_member(42)
        non_owner_admin = guild.get_member(41)
        bot_member = guild.get_member(500)
        role_ordinary = guild.get_role(102)
        role_staff = guild.get_role(103)

        # 1. Template engine safely formats all 8 placeholders without double-substitution
        sample = MagicMock(spec=discord.Member)
        sample.id = 42
        sample.display_name = "Mây {server}"
        sample.__str__.return_value = "may_moonys"
        sample.guild = guild
        sample.created_at = datetime(2024, 1, 1, tzinfo=UTC)
        sample.joined_at = None
        rendered = render_greeter_text(
            "{user}|{username}|{tag}|{user_id}|{server}|{member_count}|{created_relative}|{joined_relative}",
            sample,
            guild,
        )
        self.assertIn("<@42>", rendered)
        self.assertIn("Mây {server}", rendered)
        self.assertIn("may_moonys", rendered)
        self.assertIn(guild.name, rendered)
        self.assertIn(f"<t:{int(sample.created_at.timestamp())}:R>", rendered)
        self.assertIn("Không rõ", rendered)

        sample.joined_at = datetime(2025, 5, 10, tzinfo=UTC)
        self.assertIn(
            f"<t:{int(sample.joined_at.timestamp())}:R>",
            render_greeter_text("{joined_relative}", sample, guild),
        )

        # Color + thumbnail parser handles combined & single values and rejects garbage
        self.assertEqual(
            parse_color_and_thumbnail("#FF8FA3 | server", "#C8B6FF", "user"),
            ("#FF8FA3", "server"),
        )
        self.assertEqual(
            parse_color_and_thumbnail("none", "#C8B6FF", "user"),
            ("#C8B6FF", "none"),
        )
        with self.assertRaises(Problem):
            parse_color_and_thumbnail("#ZZZZZZ | invalid", "#C8B6FF", "user")

        # 2. /welcome allows Administrator, Owner Server & Owner BOT; denies non-admins; has greeter & wlc aliases
        welcome_cmd = self.bot.get_command("welcome")
        self.assertIsNotNone(welcome_cmd)
        self.assertIn("greeter", welcome_cmd.aliases)
        self.assertIn("wlc", welcome_cmd.aliases)

        real_admin = MagicMock(spec=discord.Member)
        real_admin.id = 88
        real_admin.guild = guild
        real_admin.top_role = guild.get_role(101)
        real_admin.guild_permissions = discord.Permissions(administrator=True)

        def _make_interaction(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.channel = guild.get_channel(201)
            inter.user = user
            inter.message = MagicMock(spec=discord.Message)
            inter.message.edit = AsyncMock()
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock()
            inter.response.send_message = AsyncMock()
            inter.response.send_modal = AsyncMock()
            inter.edit_original_response = AsyncMock(return_value=inter.message)
            inter.followup.send = AsyncMock()
            return inter

        def _make_ctx(author: discord.Member, *, with_inter: bool = False) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = author
            ctx.interaction = _make_interaction(author) if with_inter else None
            ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
            return ctx

        for denied in (member_target, non_owner_admin):
            with self.assertRaises(Problem) as err:
                await greeter_cog.welcome_panel.callback(greeter_cog, _make_ctx(denied))
            self.assertEqual(err.exception.key, "checks.admin_required")

        # Non-owner Administrator CAN open /welcome and edit Welcome settings
        admin_slash_ctx = _make_ctx(real_admin, with_inter=True)
        await greeter_cog.welcome_panel.callback(greeter_cog, admin_slash_ctx)
        admin_panel = (
            admin_slash_ctx.interaction.edit_original_response.await_args.kwargs["view"]
        )
        self.assertIsInstance(admin_panel, GreeterPanelView)
        admin_ch_inter = _make_interaction(real_admin)
        await admin_panel.set_channel(admin_ch_inter, "welcome_1", 201)
        self.assertTrue((await self.bot.db.config(guild.id)).greeter.welcome_1_enabled)
        # Non-owner Administrator cannot assign an Auto-Role >= their own top role
        with self.assertRaises(Problem) as hier_err:
            await admin_panel.set_auto_roles(
                _make_interaction(real_admin), [guild.get_role(101)]
            )
        self.assertEqual(hier_err.exception.key, "security.below_your_role")

        # 3. Owner opens /welcome (slash) -> Components V2 LayoutView + Container
        slash_ctx = _make_ctx(guild_owner, with_inter=True)
        await greeter_cog.welcome_panel.callback(greeter_cog, slash_ctx)
        panel = slash_ctx.interaction.edit_original_response.await_args.kwargs["view"]
        self.assertIsInstance(panel, GreeterPanelView)
        self.assertEqual(panel.tab, "welcome_1")
        self.assertIsInstance(panel.children[0], discord.ui.Container)

        # Select channel 201 for Welcome 1 -> auto-enables Welcome 1
        ch_inter = _make_interaction(guild_owner)
        await panel.set_channel(ch_inter, "welcome_1", 201)
        panel = ch_inter.edit_original_response.await_args.kwargs["view"]
        cfg = await self.bot.db.config(guild.id)
        self.assertTrue(cfg.greeter.welcome_1_enabled)
        self.assertEqual(cfg.greeter.welcome_1_channel_id, 201)

        # Edit Welcome 1 content, Banner GIF, color & thumbnail via Modal (<= 5 items)
        edit_inter = _make_interaction(guild_owner)
        await panel.handle_action(edit_inter, "edit")
        modal = edit_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, GreeterContentModal)
        self.assertLessEqual(len(modal.children), 5)
        modal.outside_input._value = "Chào {user} vào **{server}**!"
        modal.title_input._value = "✨ CHÀO MỪNG {username} ✨"
        modal.desc_input._value = "Thành viên thứ #{member_count}"
        modal.banner_input._value = "https://cdn.example.com/welcome.gif"
        modal.color_thumb_input._value = "#9B5DE5 | server"
        sub_inter = _make_interaction(guild_owner)
        await modal.on_submit(sub_inter)
        panel = sub_inter.edit_original_response.await_args.kwargs["view"]

        # Edit Welcome 1 footer via Footer Modal
        f_inter = _make_interaction(guild_owner)
        await panel.handle_action(f_inter, "footer")
        f_modal = f_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(f_modal, GreeterFooterModal)
        f_modal.footer_input._value = "{server} • Welcome #{member_count}"
        f_sub = _make_interaction(guild_owner)
        await f_modal.on_submit(f_sub)
        panel = f_sub.edit_original_response.await_args.kwargs["view"]

        # Switch to Tab 2 (Welcome 2) -> pick channel 202, keep plain-text default
        tab_sel = next(
            c for c in panel.walk_children() if isinstance(c, GreeterTabSelect)
        )
        tab_sel._values = ["welcome_2"]
        t2_inter = _make_interaction(guild_owner)
        await tab_sel.callback(t2_inter)
        panel = t2_inter.edit_original_response.await_args.kwargs["view"]
        self.assertEqual(panel.tab, "welcome_2")
        self.assertIsNotNone(
            next(
                (
                    c
                    for c in panel.walk_children()
                    if isinstance(c, GreeterChannelSelect)
                ),
                None,
            )
        )
        ch2_inter = _make_interaction(guild_owner)
        await panel.set_channel(ch2_inter, "welcome_2", 202)
        panel = ch2_inter.edit_original_response.await_args.kwargs["view"]

        # Toggle Welcome 2 mode Embed -> Plain Text -> verify toggle works
        mode_inter = _make_interaction(guild_owner)
        await panel.handle_action(mode_inter, "mode")
        panel = mode_inter.edit_original_response.await_args.kwargs["view"]
        self.assertTrue(
            (await self.bot.db.config(guild.id)).greeter.welcome_2_use_embed
        )
        mode_inter2 = _make_interaction(guild_owner)
        await panel.handle_action(mode_inter2, "mode")
        panel = mode_inter2.edit_original_response.await_args.kwargs["view"]
        self.assertFalse(
            (await self.bot.db.config(guild.id)).greeter.welcome_2_use_embed
        )

        # Switch to Tab 3 (Goodbye) -> pick channel 203 & click Test button
        tab_sel3 = next(
            c for c in panel.walk_children() if isinstance(c, GreeterTabSelect)
        )
        tab_sel3._values = ["goodbye"]
        t3_inter = _make_interaction(guild_owner)
        await tab_sel3.callback(t3_inter)
        panel = t3_inter.edit_original_response.await_args.kwargs["view"]
        ch3_inter = _make_interaction(guild_owner)
        await panel.set_channel(ch3_inter, "goodbye", 203)
        panel = ch3_inter.edit_original_response.await_args.kwargs["view"]

        fake_sent = SimpleNamespace(
            id=777001, jump_url="https://discord.com/channels/100/203/777001"
        )
        with patch.object(
            discord.TextChannel, "send", AsyncMock(return_value=fake_sent)
        ) as mock_test_send:
            test_inter = _make_interaction(guild_owner)
            await panel.handle_action(test_inter, "test")
            mock_test_send.assert_awaited_once()
            self.assertIn("embed", mock_test_send.await_args.kwargs)
            test_reply = test_inter.response.send_message.await_args.kwargs["embed"]
            self.assertIn("Test thành công", test_reply.title)

        # Switch to Tab 4 (Auto-Role) -> RoleSelect assigns roles cleanly
        tab_sel4 = next(
            c for c in panel.walk_children() if isinstance(c, GreeterTabSelect)
        )
        tab_sel4._values = ["autorole"]
        t4_inter = _make_interaction(guild_owner)
        await tab_sel4.callback(t4_inter)
        panel = t4_inter.edit_original_response.await_args.kwargs["view"]
        self.assertIsNotNone(
            next(
                (c for c in panel.walk_children() if isinstance(c, GreeterRoleSelect)),
                None,
            )
        )
        with patch.object(discord.Role, "is_assignable", return_value=True):
            ar_inter = _make_interaction(guild_owner)
            await panel.set_auto_roles(ar_inter, [role_ordinary, role_staff])
            panel = ar_inter.edit_original_response.await_args.kwargs["view"]

        # Verify DB persistence survives fresh cache reload
        self.bot.db._config.clear()
        reloaded = await self.bot.db.config(guild.id)
        self.assertIsInstance(reloaded.greeter, GreeterConfig)
        self.assertEqual(reloaded.greeter.welcome_1_channel_id, 201)
        self.assertEqual(reloaded.greeter.welcome_1_color, "#9B5DE5")
        self.assertEqual(reloaded.greeter.welcome_1_thumbnail_mode, "server")
        self.assertEqual(
            reloaded.greeter.welcome_1_banner_url, "https://cdn.example.com/welcome.gif"
        )
        self.assertEqual(reloaded.greeter.welcome_2_channel_id, 202)
        self.assertFalse(reloaded.greeter.welcome_2_use_embed)
        self.assertEqual(reloaded.greeter.goodbye_channel_id, 203)
        self.assertEqual(reloaded.greeter.auto_role_ids, [102, 103])

        # 4. Event listeners: on_member_join (dual welcome + auto-role) & on_member_remove (goodbye); bots skipped
        sent_by_channel: list[tuple[int, dict[str, Any]]] = []

        async def _capture_send(
            self_ch: discord.TextChannel, *args: Any, **kwargs: Any
        ) -> SimpleNamespace:
            sent_by_channel.append((self_ch.id, kwargs))
            return SimpleNamespace(
                id=1, jump_url="https://discord.com/channels/100/1/1"
            )

        with (
            patch.object(discord.Role, "is_assignable", return_value=True),
            patch.object(discord.Member, "add_roles", AsyncMock()) as mock_auto_roles,
            patch.object(discord.TextChannel, "send", _capture_send),
        ):
            # Bot join & leave must be ignored completely
            await greeter_cog.on_member_join(bot_member)
            await greeter_cog.on_member_remove(bot_member)
            mock_auto_roles.assert_not_awaited()
            self.assertEqual(sent_by_channel, [])

            # Human join triggers auto-roles (only missing role_staff) + Welcome 1 (Embed) + Welcome 2 (Plain Text)
            await greeter_cog.on_member_join(member_target)
            mock_auto_roles.assert_awaited_once()
            self.assertEqual(mock_auto_roles.await_args.args, (role_staff,))
            self.assertEqual([ch_id for ch_id, _ in sent_by_channel], [201, 202])
            w1_kwargs = sent_by_channel[0][1]
            w2_kwargs = sent_by_channel[1][1]
            self.assertIn("embed", w1_kwargs)
            self.assertEqual(
                w1_kwargs["embed"].image.url, "https://cdn.example.com/welcome.gif"
            )
            self.assertTrue(w1_kwargs["allowed_mentions"].users)
            self.assertNotIn("embed", w2_kwargs)
            self.assertIn(f"<@{member_target.id}>", w2_kwargs["content"])

            # Human leave triggers Goodbye Embed in channel 203
            sent_by_channel.clear()
            await greeter_cog.on_member_remove(member_target)
            self.assertEqual([ch_id for ch_id, _ in sent_by_channel], [203])
            self.assertIn("embed", sent_by_channel[0][1])
            self.assertIn(
                member_target.display_name, sent_by_channel[0][1]["embed"].description
            )

        # 5. /setup shortcut button opens GreeterPanelView & /help lists /welcome under [Owner Server]
        setup_view = SetupView(self.bot, guild_owner.id, reloaded, 0)
        welcome_shortcut = next(
            c
            for c in setup_view.walk_children()
            if getattr(c, "action", None) == "welcome_panel"
        )
        sc_inter = _make_interaction(guild_owner)
        await welcome_shortcut.callback(sc_inter)
        opened_panel = sc_inter.response.send_message.await_args.kwargs["view"]
        self.assertIsInstance(opened_panel, GreeterPanelView)
        self.assertTrue(sc_inter.response.send_message.await_args.kwargs["ephemeral"])

        self.assertNotIn("welcome", await help_cog._visible_commands(member_target))
        self.assertNotIn("welcome", await help_cog._visible_commands(non_owner_admin))
        admin_visible = await help_cog._visible_commands(real_admin)
        self.assertIn("welcome", admin_visible)
        self.assertEqual(admin_visible["welcome"].rank, "ADMIN")
        owner_visible = await help_cog._visible_commands(guild_owner)
        self.assertEqual(owner_visible["welcome"].rank, "ADMIN")
        self.assertIn("greeter", owner_visible["welcome"].aliases)
        self.assertIn("wlc", owner_visible["welcome"].aliases)
        self.assertIsNotNone(
            build_greeter_payload(reloaded.greeter, "welcome_1", member_target, guild)[
                1
            ]
        )
        self.assertIsInstance(
            GreeterActionButton(
                "toggle", "Test", emoji="🔘", style=discord.ButtonStyle.primary
            ),
            discord.ui.Button,
        )

    async def test_afk_setbal_giveaway_presets_and_moderation_suite(self) -> None:
        import sys

        from bot.database.models import UserAFKData, UserEconomy, UserWarningsRecord

        guild = self.guild
        channel = guild.get_channel(201)
        utility_cog = self.bot.get_cog("Utility")
        econ_cog = self.bot.get_cog("Economy")
        gw_cog = self.bot.get_cog("Giveaway")
        mod_cog = self.bot.get_cog("Moderation")
        help_cog = self.bot.get_cog("Help")
        gw_mod = sys.modules["bot.cogs.giveaway"]

        guild_owner = guild.get_member(99)
        member_a = guild.get_member(41)
        member_b = guild.get_member(42)
        bot_member = guild.get_member(500)

        def _make_ctx(author: discord.Member, *, is_slash: bool = False) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.channel = channel
            ctx.author = author
            ctx.message = MagicMock(spec=discord.Message)
            ctx.message.delete = AsyncMock()
            if is_slash:
                inter = MagicMock(spec=discord.Interaction)
                inter.client = self.bot
                inter.guild = guild
                inter.channel = channel
                inter.user = author
                inter.response.is_done.return_value = False
                inter.response.defer = AsyncMock()
                inter.response.send_message = AsyncMock()
                inter.followup.send = AsyncMock()
                ctx.interaction = inter
            else:
                ctx.interaction = None
            ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
            return ctx

        # 1. AFK system: set, nickname prefix, mention reply + cooldown, and welcome-back cleanup
        afk_ctx = _make_ctx(member_a)
        with (
            patch.object(
                discord.Permissions,
                "manage_nicknames",
                new_callable=lambda: property(lambda _: True),
            ),
            patch.object(discord.Member, "edit", AsyncMock()) as mock_nick_edit,
        ):
            await utility_cog.afk.callback(utility_cog, afk_ctx, reason="Đi ăn tối")
            mock_nick_edit.assert_awaited_once()
            self.assertTrue(
                mock_nick_edit.await_args.kwargs["nick"].startswith("[AFK] ")
            )
        afk_rec = await self.bot.db.find(UserAFKData, guild.id, member_a.id)
        self.assertIsNotNone(afk_rec)
        self.assertEqual(afk_rec.reason, "Đi ăn tối")

        # Mentioning AFK member replies once and records mentions while respecting 10s cooldown
        ping_msg1 = MagicMock(spec=discord.Message)
        ping_msg1.author = member_b
        ping_msg1.guild = guild
        ping_msg1.channel = channel
        ping_msg1.content = f"<@{member_a.id}> ơi đâu rồi"
        ping_msg1.clean_content = "@user_41 ơi đâu rồi"
        ping_msg1.jump_url = "https://discord.com/channels/100/201/9001"
        ping_msg1.mentions = [member_a]
        ping_msg1.reply = AsyncMock()
        await utility_cog.on_message(ping_msg1)
        ping_msg1.reply.assert_awaited_once()
        self.assertIn(
            "Đi ăn tối", ping_msg1.reply.await_args.kwargs["embed"].description
        )

        ping_msg2 = MagicMock(spec=discord.Message)
        ping_msg2.author = member_b
        ping_msg2.guild = guild
        ping_msg2.channel = channel
        ping_msg2.content = f"<@{member_a.id}> ping lần 2"
        ping_msg2.clean_content = "@user_41 ping lần 2"
        ping_msg2.jump_url = "https://discord.com/channels/100/201/9002"
        ping_msg2.mentions = [member_a]
        ping_msg2.reply = AsyncMock()
        await utility_cog.on_message(ping_msg2)
        ping_msg2.reply.assert_not_awaited()
        afk_rec_after = await self.bot.db.find(UserAFKData, guild.id, member_a.id)
        self.assertEqual(len(afk_rec_after.mentions), 2)

        # Sending another mafk command does NOT accidentally clear AFK
        self_afk_msg = MagicMock(spec=discord.Message)
        self_afk_msg.author = member_a
        self_afk_msg.guild = guild
        self_afk_msg.channel = channel
        self_afk_msg.content = "mafk ngủ tiếp"
        self_afk_msg.clean_content = "mafk ngủ tiếp"
        self_afk_msg.mentions = []
        await utility_cog.on_message(self_afk_msg)
        self.assertIsNotNone(await self.bot.db.find(UserAFKData, guild.id, member_a.id))

        # Returning AFK user sends a normal message -> deletes AFK, strips nick, sends welcome back (delete_after=10)
        back_msg = MagicMock(spec=discord.Message)
        back_msg.author = member_a
        back_msg.guild = guild
        back_msg.channel = channel
        back_msg.content = "mình về rồi"
        back_msg.clean_content = "mình về rồi"
        back_msg.mentions = []
        with patch.object(discord.TextChannel, "send", AsyncMock()) as mock_back_send:
            await utility_cog.on_message(back_msg)
            mock_back_send.assert_awaited_once()
            self.assertEqual(mock_back_send.await_args.kwargs["delete_after"], 10)
            back_embed = mock_back_send.await_args.kwargs["embed"]
            self.assertIn("Chào mừng quay trở lại", back_embed.title)
            self.assertIn("ơi đâu rồi", back_embed.description)
        self.assertIsNone(await self.bot.db.find(UserAFKData, guild.id, member_a.id))

        # 2. /setbal locked to Owner Server / Owner BOT; supports set, add, remove (clamped at 0)
        with self.assertRaises(RankDenied) as sb_err:
            await econ_cog.setbal.callback(
                econ_cog, _make_ctx(member_a), member_b, "set", 500
            )
        self.assertEqual(sb_err.exception.rank, "Owner Server")
        with self.assertRaises(Problem):
            await econ_cog.setbal.callback(
                econ_cog, _make_ctx(guild_owner), bot_member, "set", 500
            )

        sb1 = _make_ctx(guild_owner)
        await econ_cog.setbal.callback(econ_cog, sb1, member_b, "set", 1000)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, guild.id, member_b.id)).balance, 1000
        )
        sb2 = _make_ctx(guild_owner)
        await econ_cog.setbal.callback(econ_cog, sb2, member_b, "add", 250)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, guild.id, member_b.id)).balance, 1250
        )
        sb3 = _make_ctx(guild_owner)
        await econ_cog.setbal.callback(econ_cog, sb3, member_b, "remove", 5000)
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, guild.id, member_b.id)).balance, 0
        )
        self.assertIn("-1,250", sb3.send.await_args.kwargs["embed"].description)

        # 3. Giveaway multi-template presets: pre-seeded, switch, save custom, delete, autocomplete & /gcreate
        init_cfg = await self.bot.db.config(guild.id)
        self.assertTrue(
            {"default", "nitro", "mooncoin"}.issubset(init_cfg.giveaway_presets)
        )

        gc_ctx = _make_ctx(guild_owner)
        await gw_cog.gconfig.callback(gw_cog, gc_ctx)
        gc_view = gc_ctx.send.await_args.kwargs["view"]
        preset_select = next(
            c for c in gc_view.walk_children() if isinstance(c, discord.ui.Select)
        )

        def _make_gc_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.user = user
            inter.message = gc_view.message
            inter.response.is_done.return_value = False
            inter.response.send_modal = AsyncMock()
            inter.response.edit_message = AsyncMock()
            inter.edit_original_response = AsyncMock()
            return inter

        # Switch to built-in "nitro" preset
        preset_select._values = ["nitro"]
        sw_inter = _make_gc_inter(guild_owner)
        await preset_select.callback(sw_inter)
        self.assertEqual(
            (await self.bot.db.config(guild.id)).active_giveaway_preset, "nitro"
        )
        self.assertEqual(
            sw_inter.response.edit_message.await_args.kwargs["view"].accent_color,
            0xFF73FA,
        )

        # Save custom preset "vip" via modal
        save_btn = next(
            c
            for c in gc_view.walk_children()
            if getattr(c, "action", None) == "save_preset"
        )
        sp_inter = _make_gc_inter(guild_owner)
        await save_btn.callback(sp_inter)
        preset_modal = sp_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(preset_modal, gw_mod.GConfigSavePresetModal)
        preset_modal.name_input._value = "vip"
        sp_sub = _make_gc_inter(guild_owner)
        await preset_modal.on_submit(sp_sub)
        self.assertIn("vip", (await self.bot.db.config(guild.id)).giveaway_presets)

        # Autocomplete lists saved presets including vip & nitro
        ac_inter = MagicMock(spec=discord.Interaction)
        ac_inter.guild = guild
        choices = await gw_cog.gcreate_template_autocomplete(ac_inter, "")
        self.assertIn("vip", [c.value for c in choices])
        self.assertIn("nitro", [c.value for c in choices])

        # /gcreate with explicit template="nitro" renders Nitro preset and stores template_name
        posted_gw = MagicMock()
        posted_gw.id = 77999
        posted_gw.edit = AsyncMock()
        posted_gw.delete = AsyncMock()
        posted_gw.add_reaction = AsyncMock()
        with patch.object(
            discord.TextChannel, "send", AsyncMock(return_value=posted_gw)
        ) as mock_gw_send:
            await gw_cog.gcreate.callback(
                gw_cog,
                _make_ctx(guild_owner),
                "Nitro Classic",
                "10m",
                template="nitro",
            )
            sent_card = mock_gw_send.await_args.kwargs["view"]
            self.assertIsInstance(sent_card, gw_mod.GiveawayCardView)
            self.assertEqual(sent_card.accent_color, 0xFF73FA)
            self.assertIn("NITRO BOOST GIVEAWAY", sent_card.outside_text)
        saved_gw = await self.bot.db.find(GiveawayData, guild.id, 77999)
        self.assertEqual(saved_gw.template_name, "nitro")

        # Delete custom preset "vip" succeeds; deleting "default" is blocked
        del_btn = next(
            c
            for c in gc_view.walk_children()
            if getattr(c, "action", None) == "delete_preset"
        )
        await del_btn.callback(_make_gc_inter(guild_owner))
        self.assertNotIn("vip", (await self.bot.db.config(guild.id)).giveaway_presets)
        with self.assertRaises(Problem):
            await gc_view.handle_action(_make_gc_inter(guild_owner), "delete_preset")

        # 4. Moderation Suite: hierarchy guards, DM + Security Log, ban/unban/mute/unmute/kick/warn/warnings/clearwarns/purge
        await self.bot.db.configure(guild.id, logs=201)

        # Regular member without permissions is rejected
        with self.assertRaises(Problem):
            await mod_cog.ban.callback(mod_cog, _make_ctx(member_a), member_b)

        # Moderator cannot punish guild owner, bot, self, or equal/higher role
        mod_member = MagicMock(spec=discord.Member)
        mod_member.id = 601
        mod_member.mention = "<@601>"
        mod_member.guild = guild
        mod_member.top_role = guild.get_role(102)
        mod_member.guild_permissions = discord.Permissions(
            ban_members=True,
            kick_members=True,
            moderate_members=True,
            manage_messages=True,
        )
        for blocked_target in (mod_member, bot_member, guild_owner, member_b):
            with self.assertRaises(Problem):
                await mod_cog.kick.callback(
                    mod_cog, _make_ctx(mod_member), blocked_target
                )

        # Ban & Unban with DM before ban + Security Log
        with (
            patch.object(discord.Member, "send", AsyncMock()) as mock_dm,
            patch.object(discord.Guild, "ban", AsyncMock()) as mock_ban,
            patch.object(discord.TextChannel, "send", AsyncMock()) as mock_log,
        ):
            ban_ctx = _make_ctx(guild_owner)
            await mod_cog.ban.callback(
                mod_cog, ban_ctx, member_b, reason="Spam link", delete_days=3
            )
            mock_dm.assert_awaited_once()
            mock_ban.assert_awaited_once()
            self.assertEqual(
                mock_ban.await_args.kwargs["delete_message_seconds"], 3 * 86400
            )
            mock_log.assert_awaited_once()

        with (
            patch.object(discord.Guild, "unban", AsyncMock()) as mock_unban,
            patch.object(discord.TextChannel, "send", AsyncMock()),
        ):
            await mod_cog.unban.callback(
                mod_cog,
                _make_ctx(guild_owner),
                str(member_b.id),
                reason="Đã kháng nghị",
            )
            mock_unban.assert_awaited_once()

        # Mute (>28d rejected), valid mute & unmute
        with self.assertRaises(Problem):
            await mod_cog.mute.callback(
                mod_cog, _make_ctx(guild_owner), member_b, "30d", reason="Quá hạn"
            )
        with (
            patch.object(discord.Member, "send", AsyncMock()),
            patch.object(discord.Member, "timeout", AsyncMock()) as mock_timeout,
            patch.object(discord.TextChannel, "send", AsyncMock()),
        ):
            await mod_cog.mute.callback(
                mod_cog, _make_ctx(guild_owner), member_b, "15m", reason="Spam chat"
            )
            mock_timeout.assert_awaited_once()
            self.assertEqual(mock_timeout.await_args.args[0], timedelta(minutes=15))

        with (
            patch.object(discord.Member, "is_timed_out", return_value=True),
            patch.object(discord.Member, "timeout", AsyncMock()) as mock_unmute,
            patch.object(discord.TextChannel, "send", AsyncMock()),
        ):
            await mod_cog.unmute.callback(
                mod_cog, _make_ctx(guild_owner), member_b, reason="Hết phạt"
            )
            mock_unmute.assert_awaited_once()
            self.assertIsNone(mock_unmute.await_args.args[0])

        # Kick
        with (
            patch.object(discord.Member, "send", AsyncMock()),
            patch.object(discord.Member, "kick", AsyncMock()) as mock_kick,
            patch.object(discord.TextChannel, "send", AsyncMock()),
        ):
            await mod_cog.kick.callback(
                mod_cog, _make_ctx(guild_owner), member_b, reason="Quấy rối"
            )
            mock_kick.assert_awaited_once()

        # Warn -> Warnings -> Clearwarns persistence
        with (
            patch.object(discord.Member, "send", AsyncMock()),
            patch.object(discord.TextChannel, "send", AsyncMock()),
        ):
            await mod_cog.warn.callback(
                mod_cog,
                _make_ctx(guild_owner),
                member_b,
                reason="Ngôn từ không phù hợp",
            )
        w_rec = await self.bot.db.find(UserWarningsRecord, guild.id, member_b.id)
        self.assertIsNotNone(w_rec)
        self.assertEqual(len(w_rec.warnings), 1)

        warns_ctx = _make_ctx(guild_owner)
        await mod_cog.warnings.callback(mod_cog, warns_ctx, member_b)
        self.assertIn(
            "Ngôn từ không phù hợp",
            warns_ctx.send.await_args.kwargs["embed"].description,
        )

        with patch.object(discord.TextChannel, "send", AsyncMock()):
            await mod_cog.clearwarns.callback(mod_cog, _make_ctx(guild_owner), member_b)
        self.assertIsNone(
            await self.bot.db.find(UserWarningsRecord, guild.id, member_b.id)
        )

        # Purge (filtered by user + range check)
        with self.assertRaises(Problem):
            await mod_cog.purge.callback(mod_cog, _make_ctx(guild_owner), 101)
        with (
            patch.object(
                discord.TextChannel,
                "purge",
                AsyncMock(return_value=[object(), object(), object()]),
            ) as mock_purge,
            patch.object(discord.TextChannel, "send", AsyncMock()) as mock_ch_send,
        ):
            await mod_cog.purge.callback(mod_cog, _make_ctx(guild_owner), 5, member_b)
            mock_purge.assert_awaited_once()
            self.assertGreaterEqual(mock_ch_send.await_count, 1)

        # 5. /help visibility & compact badges
        owner_vis = await help_cog._visible_commands(guild_owner)
        self.assertEqual(owner_vis["setbal"].badge, "[Owner Server]")
        self.assertIn("afk", await help_cog._visible_commands(member_a))
        self.assertNotIn("ban", await help_cog._visible_commands(member_a))
        self.assertIn("ban", await help_cog._visible_commands(mod_member))
        self.assertIn("purge", await help_cog._visible_commands(mod_member))

    async def test_voice_stay_247_treoroom_roiroom_and_watchdog(self) -> None:
        guild = self.guild
        voice_cog = self.bot.get_cog("VoiceStay")
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_regular = guild.get_member(41)
        bot_member = guild.get_member(500)
        self.bot._connection._guilds[guild.id] = guild

        voice_ch1 = discord.VoiceChannel(
            state=self.bot._connection,
            guild=guild,
            data={
                "id": "250",
                "type": 2,
                "name": "Phòng Treo 1",
                "position": 0,
                "bitrate": 64000,
                "user_limit": 0,
                "permission_overwrites": [],
            },
        )
        voice_ch2 = discord.VoiceChannel(
            state=self.bot._connection,
            guild=guild,
            data={
                "id": "251",
                "type": 2,
                "name": "Phòng Treo 2",
                "position": 1,
                "bitrate": 64000,
                "user_limit": 0,
                "permission_overwrites": [],
            },
        )
        guild._add_channel(voice_ch1)
        guild._add_channel(voice_ch2)

        def _make_ctx(author: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.channel = guild.get_channel(201)
            ctx.author = author
            ctx.interaction = None
            ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
            return ctx

        # 1. Permissions & aliases check
        treo_cmd = self.bot.get_command("treoroom")
        roi_cmd = self.bot.get_command("roiroom")
        self.assertEqual(set(treo_cmd.aliases), {"treo", "join247", "247"})
        self.assertEqual(set(roi_cmd.aliases), {"roi", "leave247"})
        with self.assertRaises(RankDenied) as r_err:
            await voice_cog.treoroom.callback(
                voice_cog, _make_ctx(member_regular), voice_ch1
            )
        self.assertEqual(r_err.exception.rank, "Owner Server")

        # 2. Missing channel when caller is not in a voice channel raises clean Problem
        with self.assertRaises(Problem):
            await voice_cog.treoroom.callback(voice_cog, _make_ctx(guild_owner), None)

        # 3. Caller in voice channel with channel=None auto-detects caller's channel & connects
        fake_vc = MagicMock(spec=discord.VoiceClient)
        fake_vc.is_connected.return_value = True
        fake_vc.channel = voice_ch1
        fake_vc.move_to = AsyncMock()
        fake_vc.disconnect = AsyncMock()

        allow_perms = discord.Permissions(view_channel=True, connect=True)
        with (
            patch.object(
                discord.Member,
                "voice",
                new_callable=lambda: property(
                    lambda _: SimpleNamespace(channel=voice_ch1)
                ),
            ),
            patch.object(
                discord.VoiceChannel, "permissions_for", return_value=allow_perms
            ),
            patch.object(
                discord.VoiceChannel,
                "connect",
                AsyncMock(return_value=fake_vc),
            ) as mock_connect,
        ):
            t_ctx = _make_ctx(guild_owner)
            await voice_cog.treoroom.callback(
                voice_cog, t_ctx, None, mute=True, deaf=True
            )
            mock_connect.assert_awaited_once_with(
                self_mute=True, self_deaf=True, reconnect=True
            )
            embed = t_ctx.send.await_args.kwargs["embed"]
            self.assertIn("Đã bật treo phòng thoại 24/7", embed.title)
            self.assertIn("<#250>", embed.description)

        cfg = await self.bot.db.config(guild.id)
        self.assertTrue(cfg.voice_stay_enabled)
        self.assertEqual(cfg.voice_stay_channel_id, 250)
        self.assertTrue(cfg.voice_stay_mute)
        self.assertTrue(cfg.voice_stay_deaf)

        # 4. Running /treoroom on a second room while already connected moves & updates voice state
        with (
            patch.object(
                discord.Guild,
                "voice_client",
                new_callable=lambda: property(lambda _: fake_vc),
            ),
            patch.object(
                discord.VoiceChannel, "permissions_for", return_value=allow_perms
            ),
            patch.object(
                discord.Guild, "change_voice_state", AsyncMock()
            ) as mock_change_vs,
        ):
            await voice_cog.treoroom.callback(
                voice_cog, _make_ctx(guild_owner), voice_ch2, mute=False, deaf=True
            )
            fake_vc.move_to.assert_awaited_once_with(voice_ch2)
            mock_change_vs.assert_awaited_once_with(
                channel=voice_ch2, self_mute=False, self_deaf=True
            )
            fake_vc.channel = voice_ch2

        # 5. Auto-reconnect on_voice_state_update with backoff retry when disconnected unexpectedly
        call_count = 0

        async def _flaky_connect(*args: Any, **kwargs: Any) -> MagicMock:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise TimeoutError("Temporary voice gateway timeout")
            return fake_vc

        before_vs = MagicMock(spec=discord.VoiceState)
        before_vs.channel = voice_ch2
        after_vs = MagicMock(spec=discord.VoiceState)
        after_vs.channel = None

        with (
            patch("bot.cogs.voice_stay.asyncio.sleep", AsyncMock()),
            patch.object(
                discord.VoiceChannel, "permissions_for", return_value=allow_perms
            ),
            patch.object(
                discord.VoiceChannel, "connect", side_effect=_flaky_connect
            ) as mock_reconn,
        ):
            await voice_cog.on_voice_state_update(bot_member, before_vs, after_vs)
            self.assertEqual(mock_reconn.call_count, 2)

            # Background watchdog also reconnects if voice_client is None
            reconnected = await voice_cog.check_all_guilds()
            self.assertEqual(reconnected, 1)

        # 6. /roiroom disables voice_stay_enabled first and disconnects voice_client
        with patch.object(
            discord.Guild,
            "voice_client",
            new_callable=lambda: property(lambda _: fake_vc),
        ):
            r_ctx = _make_ctx(guild_owner)
            await voice_cog.roiroom.callback(voice_cog, r_ctx)
            fake_vc.disconnect.assert_awaited_once_with(force=True)
            left_embed = r_ctx.send.await_args.kwargs["embed"]
            self.assertIn("Đã rời phòng thoại", left_embed.title)

        cfg_after = await self.bot.db.config(guild.id)
        self.assertFalse(cfg_after.voice_stay_enabled)
        self.assertIsNone(cfg_after.voice_stay_channel_id)

        # Calling /roiroom again when already off raises clean Problem
        with self.assertRaises(Problem):
            await voice_cog.roiroom.callback(voice_cog, _make_ctx(guild_owner))

        # 7. /help shows /treoroom and /roiroom under [Owner Server]
        self.assertNotIn("treoroom", await help_cog._visible_commands(member_regular))
        owner_vis = await help_cog._visible_commands(guild_owner)
        self.assertEqual(owner_vis["treoroom"].badge, "[Owner Server]")
        self.assertEqual(owner_vis["roiroom"].badge, "[Owner Server]")

    async def test_autoresponder_cache_matching_cooldowns_dashboard_v2_and_help(
        self,
    ) -> None:
        from bot.ui.autoresponder_v2 import (
            AddAutoResponderModal,
            AutoResponderPanelView,
            EditAutoResponderModal,
        )

        guild = self.guild
        cog = self.bot.get_cog("AutoResponder")
        help_cog = self.bot.get_cog("Help")
        member_regular = guild.get_member(41)
        member_admin = guild.get_member(42)
        guild_owner = guild.get_member(99)
        bot_owner = MagicMock(spec=discord.Member)
        bot_owner.id = 777
        bot_owner.guild = guild
        bot_owner.guild_permissions = discord.Permissions.none()

        now = 1000.0
        cog.clock = lambda: now

        # 1. Alias check (mar / m!ar / m!autoresponder / m!autoreply) & strict @is_guild_owner() lock
        ar_cmd = self.bot.get_command("autores")
        self.assertIsNotNone(ar_cmd)
        self.assertEqual(set(ar_cmd.aliases), {"ar", "autoresponder", "autoreply"})

        def _make_ctx(author: discord.Member, *, slash: bool = False) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = author
            ctx.channel = guild.get_channel(201)
            msg = MagicMock()
            msg.edit = AsyncMock()
            if slash:
                inter = MagicMock(spec=discord.Interaction)
                inter.client = self.bot
                inter.guild = guild
                inter.user = author
                inter.response.is_done.return_value = False
                inter.response.defer = AsyncMock()
                inter.edit_original_response = AsyncMock(return_value=msg)
                ctx.interaction = inter
            else:
                ctx.interaction = None
            ctx.send = AsyncMock(return_value=msg)
            return ctx

        for denied in (member_regular, member_admin):
            with self.assertRaises(RankDenied) as err:
                await cog.autores_panel.callback(cog, _make_ctx(denied))
            self.assertEqual(err.exception.rank, "Owner Server")

        with patch.object(self.bot, "is_owner", AsyncMock(return_value=True)):
            bo_ctx = _make_ctx(bot_owner, slash=True)
            await cog.autores_panel.callback(cog, bo_ctx)
            bo_ctx.interaction.response.defer.assert_awaited_once_with(
                ephemeral=True, thinking=True
            )
            self.assertIsInstance(
                bo_ctx.interaction.edit_original_response.await_args.kwargs["view"],
                AutoResponderPanelView,
            )

        # 2. Guild Owner opens Components V2 dashboard & adds Rule 1 via Add Modal
        owner_ctx = _make_ctx(guild_owner)
        await cog.autores_panel.callback(cog, owner_ctx)
        panel: AutoResponderPanelView = owner_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(panel, discord.ui.LayoutView)
        self.assertLessEqual(panel.total_children_count, 40)
        self.assertEqual(
            panel.to_components()[0]["type"], discord.ComponentType.container.value
        )

        def _panel_btn(action: str) -> discord.ui.Button:
            return next(
                c
                for c in panel.walk_children()
                if isinstance(c, discord.ui.Button)
                and getattr(c, "action", None) == action
            )

        def _make_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.user = user
            inter.message = panel.message
            inter.response.is_done.return_value = False
            inter.response.send_modal = AsyncMock()
            inter.response.edit_message = AsyncMock()
            inter.edit_original_response = AsyncMock()
            return inter

        with self.assertRaises(RankDenied):
            await panel.interaction_check(_make_inter(member_admin))

        add_inter = _make_inter(guild_owner)
        await _panel_btn("add").callback(add_inter)
        add_modal = add_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(add_modal, AddAutoResponderModal)
        add_modal.trigger_input._value = "mọi người ơi"
        add_modal.mode_input._value = "contains"
        add_modal.response_input._value = (
            "Chào {user} ({username}) tại {channel}!\\n"
            "Chào mừng đến **{server}** ({member_count} TV) <:moon:123456789012345678>"
        )
        add_modal.options_input._value = "embed=no, reply=yes, cooldown=5"
        sub_add = _make_inter(guild_owner)
        await add_modal.on_submit(sub_add)
        self.assertEqual(len(panel.rules), 1)
        rule1_id = panel.rules[0].rule_id
        self.assertEqual(len(rule1_id), 6)
        self.assertLessEqual(panel.total_children_count, 40)
        self.assertIn(rule1_id, panel.full_text)

        # Invalid regex rejected cleanly on Add Modal
        add_modal.trigger_input._value = "[unclosed"
        add_modal.mode_input._value = "regex"
        with self.assertRaises(Problem):
            await add_modal.on_submit(_make_inter(guild_owner))

        # Add Rule 2 (regex + embed + delete_trigger)
        add_modal.trigger_input._value = r"^(mua|buy)\s+nitro$"
        add_modal.mode_input._value = "regex"
        add_modal.response_input._value = "Ghé kênh shop của {server} nha {user}!"
        add_modal.options_input._value = "embed=yes, reply=no, delete=yes, cooldown=10"
        await add_modal.on_submit(_make_inter(guild_owner))
        self.assertEqual(len(panel.rules), 2)
        rule2_id = panel.rules[1].rule_id

        # 3. Rule Selector Select + Edit Modal + Toggle Embed + Toggle Enabled + ChannelSelect
        rule_select = next(
            c for c in panel.walk_children() if isinstance(c, discord.ui.Select)
        )
        rule_select._values = [rule2_id]
        await rule_select.callback(_make_inter(guild_owner))
        self.assertEqual(panel.selected_rule_id, rule2_id)

        edit_inter = _make_inter(guild_owner)
        await _panel_btn("edit").callback(edit_inter)
        edit_modal = edit_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(edit_modal, EditAutoResponderModal)
        edit_modal.trigger_input._value = r"^(mua|buy)\s+nitro$"
        edit_modal.mode_cooldown_input._value = "regex | 10"
        edit_modal.response_input._value = "Ghé kênh shop của {server} nha {user}!"
        edit_modal.embed_title_color_input._value = "Shop Nitro {server} | #FF73FA"
        edit_modal.embed_image_input._value = "https://cdn.example.com/nitro.gif"
        await edit_modal.on_submit(_make_inter(guild_owner))
        self.assertEqual(panel.selected_rule.embed_title, "Shop Nitro {server}")
        self.assertEqual(panel.selected_rule.embed_color, "#FF73FA")
        self.assertEqual(
            panel.selected_rule.embed_image_url, "https://cdn.example.com/nitro.gif"
        )

        # Restrict Rule 2 to channel 202 via ChannelSelect
        ch_select = next(
            c for c in panel.walk_children() if isinstance(c, discord.ui.ChannelSelect)
        )
        ch_select._values = [SimpleNamespace(id=202)]
        await ch_select.callback(_make_inter(guild_owner))
        self.assertEqual(panel.selected_rule.allowed_channel_ids, [202])

        # 4. In-memory cache: on_message executes with ZERO DB reads
        def _make_msg(
            content: str,
            *,
            channel_id: int = 201,
            author: discord.Member | MagicMock = member_regular,
            in_dm: bool = False,
        ) -> MagicMock:
            msg = MagicMock(spec=discord.Message)
            msg.content = content
            msg.author = author
            msg.guild = None if in_dm else guild
            ch = MagicMock(spec=discord.TextChannel)
            ch.id = channel_id
            ch.send = AsyncMock()
            msg.channel = ch
            msg.reply = AsyncMock()
            msg.delete = AsyncMock()
            return msg

        with patch.object(
            self.bot.db,
            "autoresponder_rules",
            AsyncMock(
                side_effect=AssertionError("DB must not be queried on cache hit")
            ),
        ):
            # Bot message, DM, empty message, m! command, compact m-command are all ignored
            bot_author = MagicMock(spec=discord.Member)
            bot_author.bot = True
            for ignored in (
                _make_msg("mọi người ơi", author=bot_author),
                _make_msg("mọi người ơi", in_dm=True),
                _make_msg("   "),
                _make_msg("m!bal mọi người ơi"),
                _make_msg("mar mọi người ơi"),
                _make_msg("mbal mọi người ơi"),
            ):
                await cog.on_message(ignored)
                ignored.reply.assert_not_awaited()
                ignored.channel.send.assert_not_awaited()

            # Normal Vietnamese message starting with 'm' STILL triggers Rule 1!
            msg1 = _make_msg("MỌI NGƯỜI ƠI giúp mình với", channel_id=201)
            await cog.on_message(msg1)
            msg1.reply.assert_awaited_once()
            r_kwargs = msg1.reply.await_args.kwargs
            self.assertFalse(r_kwargs["mention_author"])
            self.assertTrue(r_kwargs["allowed_mentions"].users)
            self.assertFalse(r_kwargs["allowed_mentions"].roles)
            self.assertFalse(r_kwargs["allowed_mentions"].everyone)
            self.assertIn(f"<@{member_regular.id}>", r_kwargs["content"])
            self.assertIn(member_regular.display_name, r_kwargs["content"])
            self.assertIn("<#201>", r_kwargs["content"])
            self.assertIn(guild.name, r_kwargs["content"])
            self.assertIn("\n", r_kwargs["content"])
            self.assertIn("<:moon:123456789012345678>", r_kwargs["content"])

            # Per-channel cooldown blocks immediate repeat in channel 201
            now += 2.0
            msg1_cd = _make_msg("mọi người ơi lần 2", channel_id=201)
            await cog.on_message(msg1_cd)
            msg1_cd.reply.assert_not_awaited()

            # Different channel 202 is NOT blocked by channel 201 cooldown
            msg1_other_ch = _make_msg("mọi người ơi ở kênh khác", channel_id=202)
            await cog.on_message(msg1_other_ch)
            msg1_other_ch.reply.assert_awaited_once()

            # After cooldown expires (5s), channel 201 works again
            now += 4.0
            msg1_after_cd = _make_msg("mọi người ơi sau cooldown", channel_id=201)
            await cog.on_message(msg1_after_cd)
            msg1_after_cd.reply.assert_awaited_once()

            # Rule 2 restricted to channel 202: ignored in 201, fires in 202 with delete_trigger + Embed
            msg2_wrong_ch = _make_msg("buy nitro", channel_id=201)
            await cog.on_message(msg2_wrong_ch)
            msg2_wrong_ch.channel.send.assert_not_awaited()

            msg2_ok = _make_msg("BUY NITRO", channel_id=202)
            await cog.on_message(msg2_ok)
            msg2_ok.delete.assert_awaited_once()
            msg2_ok.reply.assert_not_awaited()
            msg2_ok.channel.send.assert_awaited_once()
            sent_embed = msg2_ok.channel.send.await_args.kwargs["embed"]
            self.assertEqual(sent_embed.title, f"Shop Nitro {guild.name}")
            self.assertEqual(sent_embed.color, discord.Color(0xFF73FA))
            self.assertEqual(sent_embed.image.url, "https://cdn.example.com/nitro.gif")

            # Exact & startswith match modes + true priority stop when 2 rules both match
            from bot.database.models import AutoResponderRule

            await cog.save_rule(
                AutoResponderRule(
                    rule_id="ex0001",
                    guild_id=guild.id,
                    trigger="ping",
                    match_mode="exact",
                    response_text="pong!",
                    cooldown_seconds=0,
                )
            )
            await cog.save_rule(
                AutoResponderRule(
                    rule_id="sw0002",
                    guild_id=guild.id,
                    trigger="mọi người",
                    match_mode="startswith",
                    response_text="SECOND RULE SHOULD NOT FIRE",
                    cooldown_seconds=0,
                )
            )
            msg_exact_miss = _make_msg("ping pong", channel_id=201)
            await cog.on_message(msg_exact_miss)
            msg_exact_miss.reply.assert_not_awaited()

            msg_exact_hit = _make_msg("  PING  ", channel_id=201)
            await cog.on_message(msg_exact_hit)
            msg_exact_hit.reply.assert_awaited_once()
            self.assertEqual(msg_exact_hit.reply.await_args.kwargs["content"], "pong!")

            msg_sw_hit = _make_msg("Mọi người khỏe không", channel_id=201)
            await cog.on_message(msg_sw_hit)
            msg_sw_hit.reply.assert_awaited_once()
            self.assertEqual(
                msg_sw_hit.reply.await_args.kwargs["content"],
                "SECOND RULE SHOULD NOT FIRE",
            )

            # Priority stop: "mọi người ơi" matches BOTH Rule 1 (contains) & sw0002 (startswith) -> only Rule 1 fires!
            now += 15.0
            msg_both = _make_msg("mọi người ơi", channel_id=202)
            await cog.on_message(msg_both)
            msg_both.reply.assert_awaited_once()
            self.assertIn("Chào mừng đến", msg_both.reply.await_args.kwargs["content"])

            # Delete trigger Forbidden fallback does not crash and still sends reply
            now += 15.0
            msg_forbid = _make_msg("buy nitro", channel_id=202)
            msg_forbid.delete = AsyncMock(
                side_effect=discord.Forbidden(MagicMock(), "Missing Manage Messages")
            )
            await cog.on_message(msg_forbid)
            msg_forbid.channel.send.assert_awaited_once()

            await cog.delete_rule(guild.id, "ex0001")
            await cog.delete_rule(guild.id, "sw0002")

        # 5. Toggle enabled, toggle embed, delete rule, and timeout lock
        await _panel_btn("toggle_enabled").callback(_make_inter(guild_owner))
        self.assertFalse(panel.selected_rule.enabled)
        await _panel_btn("toggle_embed").callback(_make_inter(guild_owner))
        self.assertFalse(panel.selected_rule.use_embed)

        # Disabled Rule 2 no longer fires
        now += 20.0
        msg2_disabled = _make_msg("mua nitro", channel_id=202)
        await cog.on_message(msg2_disabled)
        msg2_disabled.channel.send.assert_not_awaited()

        # Delete Rule 2 via button
        await _panel_btn("delete").callback(_make_inter(guild_owner))
        self.assertEqual([r.rule_id for r in panel.rules], [rule1_id])

        # Timeout disables all interactive controls
        await panel.on_timeout()
        self.assertTrue(
            all(
                c.disabled
                for c in panel.walk_children()
                if isinstance(
                    c, (discord.ui.Button, discord.ui.Select, discord.ui.ChannelSelect)
                )
            )
        )

        # 6. /help integration under [Owner Server] with mar alias
        self.assertNotIn("autores", await help_cog._visible_commands(member_regular))
        owner_vis = await help_cog._visible_commands(guild_owner)
        self.assertEqual(owner_vis["autores"].badge, "[Owner Server]")
        self.assertIn("ar", owner_vis["autores"].aliases)

    async def test_security_bot_whitelist_and_owner_bot_add_exemption(self) -> None:
        guild = self.guild
        security = self.bot.get_cog("Security")
        quarantine = self.bot.get_cog("Quarantine")
        security_bot_id = 999888777
        self.bot.settings = Settings(
            "offline",
            "!",
            "",
            "test",
            Path(":memory:"),
            None,
            owner_id=None,
            security_client_id=str(security_bot_id),
        )
        await self.bot.db.configure(
            guild.id,
            trusted_bot_ids=[],
            whitelisted_user_ids=[],
            room=201,
            quarantine_role=103,
        )

        companion = MagicMock(spec=discord.Member)
        companion.id = security_bot_id
        companion.name = "MoonysSecurity"
        companion.mention = f"<@{security_bot_id}>"
        companion.bot = True
        companion.guild = guild
        companion.avatar = None
        companion.roles = [guild.default_role, guild.get_role(102)]
        companion.top_role = guild.get_role(102)
        companion.guild_permissions = discord.Permissions.none()
        companion.created_at = discord.utils.utcnow()
        companion.public_flags = discord.PublicUserFlags._from_value(0)

        # 1. Companion security bot joining is strictly whitelisted even if invited by non-owner / missing audit log
        with (
            patch.object(discord.Guild, "ban", AsyncMock()) as ban_mock,
            patch.object(discord.Member, "edit", AsyncMock()) as edit_mock,
            patch.object(quarantine, "open_case", AsyncMock()) as q_mock,
        ):
            await security.on_member_join(companion)
            await security._guard_bot_addition(
                companion, await self.bot.db.config(guild.id)
            )
            ban_mock.assert_not_awaited()
            edit_mock.assert_not_awaited()
            q_mock.assert_not_awaited()

        # 2. Companion security bot is exempt across Anti-Nuke, wave purge, mention flood, and direct _punish_actor
        config = await self.bot.db.config(guild.id)
        self.assertTrue(await security.is_nuke_exempt(guild, companion, config))
        self.assertTrue(await security.is_nuke_exempt(guild, security_bot_id, config))

        entries: list[SimpleNamespace] = [
            SimpleNamespace(
                id=9801,
                action=discord.AuditLogAction.channel_delete,
                target=SimpleNamespace(id=201),
                user_id=security_bot_id,
                created_at=discord.utils.utcnow(),
            )
        ]

        async def companion_logs(
            self_guild: discord.Guild, **kwargs: object
        ) -> AsyncIterator[SimpleNamespace]:
            for item in entries:
                yield item

        before_role = MagicMock(spec=discord.Role)
        before_role.id = 102
        before_role.name = "Ordinary"
        before_role.guild = guild
        before_role.permissions = discord.Permissions(send_messages=True)

        after_role = MagicMock(spec=discord.Role)
        after_role.id = 102
        after_role.name = "Ordinary"
        after_role.mention = "<@&102>"
        after_role.guild = guild
        after_role.permissions = discord.Permissions(
            send_messages=True, administrator=True
        )
        after_role.edit = AsyncMock()

        with (
            patch.object(discord.Guild, "audit_logs", companion_logs),
            patch.object(discord.Guild, "ban", AsyncMock()) as ban_mock,
            patch.object(discord.Member, "edit", AsyncMock()) as edit_mock,
            patch.object(quarantine, "open_case", AsyncMock()) as q_mock,
            patch.object(security, "panic_change", AsyncMock()) as panic_mock,
        ):
            await security.on_guild_channel_delete(
                SimpleNamespace(id=201, name="general", guild=guild)
            )

            entries[:] = [
                SimpleNamespace(
                    id=9802,
                    action=discord.AuditLogAction.role_delete,
                    target=SimpleNamespace(id=102),
                    user_id=security_bot_id,
                    created_at=discord.utils.utcnow(),
                )
            ]
            await security.on_guild_role_delete(
                SimpleNamespace(id=102, name="Ordinary", guild=guild)
            )

            entries[:] = [
                SimpleNamespace(
                    id=9803,
                    action=discord.AuditLogAction.role_update,
                    target=SimpleNamespace(id=102),
                    user_id=security_bot_id,
                    created_at=discord.utils.utcnow(),
                )
            ]
            await security.on_guild_role_update(before_role, after_role)
            after_role.edit.assert_not_awaited()

            entries[:] = [
                SimpleNamespace(
                    id=9804,
                    action=discord.AuditLogAction.webhook_create,
                    target=SimpleNamespace(id=9901, channel_id=201),
                    user_id=security_bot_id,
                    created_at=discord.utils.utcnow(),
                )
            ]
            await security.on_webhooks_update(guild.get_channel(201))

            for idx in range(2):
                entries[:] = [
                    SimpleNamespace(
                        id=9810 + idx,
                        action=discord.AuditLogAction.ban,
                        target=SimpleNamespace(id=4000 + idx),
                        user_id=security_bot_id,
                        created_at=discord.utils.utcnow(),
                    )
                ]
                await security.on_member_ban(guild, SimpleNamespace(id=4000 + idx))

            entries[:] = [
                SimpleNamespace(
                    id=9820,
                    action=discord.AuditLogAction.member_prune,
                    target=None,
                    user_id=security_bot_id,
                    created_at=discord.utils.utcnow(),
                )
            ]
            await security.on_member_remove(SimpleNamespace(id=4005, guild=guild))

            # Mass-mention flood from companion bot is ignored
            for _ in range(4):
                flood_msg = MagicMock(spec=discord.Message)
                flood_msg.guild = guild
                flood_msg.author = companion
                flood_msg.webhook_id = None
                flood_msg.content = "@everyone check"
                flood_msg.mention_everyone = True
                flood_msg.mentions = []
                flood_msg.channel = guild.get_channel(201)
                flood_msg.delete = AsyncMock()
                await security.on_message(flood_msg)
                flood_msg.delete.assert_not_awaited()

            # Retroactive wave purge skips companion bot even if recorded in joins and uncached
            security.joins.record(
                guild.id, companion, burst_window=10, slow_window=120, now=6000.0
            )
            banned_cnt, quar_cnt, skipped_cnt = await security._retroactive_wave_purge(
                guild, config, "burst", now=6001.0
            )
            self.assertEqual((banned_cnt, quar_cnt), (0, 0))
            self.assertGreaterEqual(skipped_cnt, 1)

            # Direct _punish_actor safeguard never strips or bans companion bot
            await security._punish_actor(
                guild, companion, config, "test", force_ban=True
            )

            ban_mock.assert_not_awaited()
            edit_mock.assert_not_awaited()
            q_mock.assert_not_awaited()
            panic_mock.assert_not_awaited()

        # 3. Guild owner (99) and OWNER_ID (914831312295165982) manually adding an untrusted bot are exempt
        new_bot = MagicMock(spec=discord.Member)
        new_bot.id = 888777666
        new_bot.name = "manualbot"
        new_bot.mention = "<@888777666>"
        new_bot.bot = True
        new_bot.guild = guild
        new_bot.avatar = None
        new_bot.top_role = guild.get_role(102)
        new_bot.created_at = discord.utils.utcnow()
        new_bot.public_flags = discord.PublicUserFlags._from_value(0)

        for idx, inviter_id in enumerate((guild.owner_id, 914831312295165982)):
            entries[:] = [
                SimpleNamespace(
                    id=9850 + idx,
                    action=discord.AuditLogAction.bot_add,
                    target=SimpleNamespace(id=new_bot.id),
                    user_id=inviter_id,
                    created_at=discord.utils.utcnow(),
                )
            ]
            with (
                patch.object(discord.Guild, "audit_logs", companion_logs),
                patch.object(discord.Guild, "ban", AsyncMock()) as ban_mock,
                patch.object(discord.Member, "edit", AsyncMock()) as edit_mock,
                patch.object(discord.Member, "send", AsyncMock()) as dm_mock,
            ):
                await security.on_member_join(new_bot)
                ban_mock.assert_not_awaited()
                edit_mock.assert_not_awaited()
                dm_mock.assert_not_awaited()

        # Non-owner (41) manually adding the same untrusted bot still triggers Anti-Nuke
        entries[:] = [
            SimpleNamespace(
                id=9860,
                action=discord.AuditLogAction.bot_add,
                target=SimpleNamespace(id=new_bot.id),
                user_id=41,
                created_at=discord.utils.utcnow(),
            )
        ]
        with (
            patch.object(discord.Guild, "audit_logs", companion_logs),
            patch.object(discord.Guild, "ban", AsyncMock()) as ban_mock,
            patch.object(discord.Member, "edit", AsyncMock()) as edit_mock,
            patch.object(discord.Member, "send", AsyncMock()) as dm_mock,
        ):
            await security.on_member_join(new_bot)
            ban_mock.assert_awaited_once()
            self.assertEqual(ban_mock.await_args.args[0].id, new_bot.id)
            edit_mock.assert_awaited_once()
            dm_mock.assert_awaited_once()

    async def test_security_panel_command_bot_add_unban_and_config(self) -> None:
        from bot.ui.security_panel_v2 import (
            AddBotModal,
            RemoveTrustedBotSelect,
            SecurityActionButton,
            SecurityChannelSelect,
            SecurityMemberRoleSelect,
            SecurityPanelView,
            parse_bot_id,
            parse_permission_mode,
        )

        guild = self.guild
        security = self.bot.get_cog("Security")
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_regular = guild.get_member(41)
        security_bot_id = 123456789012345678

        self.bot.settings = Settings(
            "offline",
            "!",
            "",
            "test",
            Path(":memory:"),
            None,
            owner_id=777,
            security_client_id=str(security_bot_id),
        )

        # 1. Command registration & parser checks
        self.assertIsNotNone(self.bot.get_command("security"))
        self.assertIsNotNone(self.bot.tree.get_command("security"))
        self.assertEqual(parse_bot_id("123456789012345678"), 123456789012345678)
        self.assertEqual(parse_bot_id("<@!123456789012345678>"), 123456789012345678)
        self.assertEqual(
            parse_bot_id(
                "https://discord.com/oauth2/authorize?client_id=555666777888&permissions=8&scope=bot"
            ),
            555666777888,
        )
        with self.assertRaises(Problem):
            parse_bot_id("not-a-bot")
        self.assertEqual(parse_permission_mode(""), "admin")
        self.assertEqual(parse_permission_mode("basic"), "basic")
        self.assertEqual(parse_permission_mode("none"), "none")
        with self.assertRaises(Problem):
            parse_permission_mode("superadmin")

        # 2. Access control: non-owner denied, owner opens panel (with shortcut bot_id)
        def _make_ctx(user: discord.Member, *, slash: bool = True) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.guild = guild
            ctx.author = user
            ctx.bot = self.bot
            ctx.send = AsyncMock(return_value=MagicMock(edit=AsyncMock()))
            if slash:
                inter = MagicMock(spec=discord.Interaction)
                inter.client = self.bot
                inter.guild = guild
                inter.user = user
                inter.response.is_done.return_value = False
                inter.response.defer = AsyncMock()
                inter.edit_original_response = AsyncMock(
                    return_value=MagicMock(edit=AsyncMock())
                )
                ctx.interaction = inter
            else:
                ctx.interaction = None
            return ctx

        with self.assertRaises(RankDenied):
            await security.security_panel.callback(security, _make_ctx(member_regular))

        owner_ctx = _make_ctx(guild_owner, slash=True)
        with patch.object(discord.Guild, "unban", AsyncMock()) as unban_shortcut:
            await security.security_panel.callback(
                security,
                owner_ctx,
                "https://discord.com/oauth2/authorize?client_id=555666777&scope=bot",
            )
            unban_shortcut.assert_awaited_once()
            self.assertEqual(unban_shortcut.await_args.args[0].id, 555666777)

        panel = owner_ctx.interaction.edit_original_response.await_args.kwargs["view"]
        self.assertIsInstance(panel, SecurityPanelView)
        self.assertLessEqual(panel.total_children_count, 40)
        self.assertEqual(
            panel.to_components()[0]["type"], discord.ComponentType.container.value
        )
        self.assertIn(555666777, (await self.bot.db.config(guild.id)).trusted_bot_ids)

        link_urls = [
            item.url
            for item in panel.walk_children()
            if isinstance(item, discord.ui.Button) and item.url
        ]
        self.assertTrue(
            any(
                f"client_id={security_bot_id}" in u and f"guild_id={guild.id}" in u
                for u in link_urls
            )
        )
        self.assertTrue(
            any(
                "client_id=555666777" in u and f"guild_id={guild.id}" in u
                for u in link_urls
            )
        )

        def _make_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.user = user
            inter.response.is_done.return_value = False
            inter.response.edit_message = AsyncMock()
            inter.response.send_modal = AsyncMock()
            inter.edit_original_response = AsyncMock()
            return inter

        def _action_btn(action: str) -> SecurityActionButton:
            for item in panel.walk_children():
                if isinstance(item, SecurityActionButton) and item.action == action:
                    return item
            raise AssertionError(f"Missing SecurityActionButton({action})")

        # 3. Prepare companion security bot (unban + whitelist)
        with patch.object(discord.Guild, "unban", AsyncMock()) as unban_sec:
            await _action_btn("prepare_security").callback(_make_inter(guild_owner))
            unban_sec.assert_awaited_once()
            self.assertEqual(unban_sec.await_args.args[0].id, security_bot_id)
        self.assertIn(
            security_bot_id, (await self.bot.db.config(guild.id)).trusted_bot_ids
        )

        # 4. AddBotModal rejects human member (41) and adds valid bot ID (777888999)
        modal_inter = _make_inter(guild_owner)
        await _action_btn("add_bot").callback(modal_inter)
        modal = modal_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, AddBotModal)
        modal.bot_input._value = "41"
        modal.perm_input._value = "admin"
        with self.assertRaises(Problem):
            await modal.on_submit(_make_inter(guild_owner))

        modal.bot_input._value = "<@777888999>"
        modal.perm_input._value = "basic"
        not_found = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "Unknown Ban"
        )
        with patch.object(discord.Guild, "unban", AsyncMock(side_effect=not_found)):
            await modal.on_submit(_make_inter(guild_owner))
        self.assertIn(777888999, (await self.bot.db.config(guild.id)).trusted_bot_ids)
        self.assertIsNotNone(panel.last_added_bot)
        self.assertEqual(panel.last_added_bot[0], 777888999)

        # 5. RemoveTrustedBotSelect removes 555666777
        remove_sel = next(
            item
            for item in panel.walk_children()
            if isinstance(item, RemoveTrustedBotSelect)
        )
        remove_sel._values = ["555666777"]
        await remove_sel.callback(_make_inter(guild_owner))
        self.assertNotIn(
            555666777, (await self.bot.db.config(guild.id)).trusted_bot_ids
        )

        # 6. Switch to Config tab: configure Member Role, Log/Verify channels, Anti-Nuke mode & 2-step /start reset
        await _action_btn("tab:config").callback(_make_inter(guild_owner))
        self.assertEqual(panel.tab, "config")
        self.assertLessEqual(panel.total_children_count, 40)

        role_sel = next(
            item
            for item in panel.walk_children()
            if isinstance(item, SecurityMemberRoleSelect)
        )
        self.assertIsNotNone(role_sel)
        with self.assertRaises(Problem):
            await panel.set_member_role(_make_inter(guild_owner), guild.default_role)
        safe_role = guild.get_role(102)
        await panel.set_member_role(_make_inter(guild_owner), safe_role)
        self.assertEqual(
            (await self.bot.db.config(guild.id)).security_member_role_id, 102
        )

        chan_selects = [
            item
            for item in panel.walk_children()
            if isinstance(item, SecurityChannelSelect)
        ]
        self.assertEqual(len(chan_selects), 2)
        await panel.set_channel(
            _make_inter(guild_owner), "security_log_channel_id", 201
        )
        await panel.set_channel(
            _make_inter(guild_owner), "security_verify_channel_id", 202
        )
        cfg = await self.bot.db.config(guild.id)
        self.assertEqual(cfg.security_log_channel_id, 201)
        self.assertEqual(cfg.security_verify_channel_id, 202)

        await _action_btn("toggle_punishment").callback(_make_inter(guild_owner))
        self.assertEqual(
            (await self.bot.db.config(guild.id)).anti_nuke_punishment, "ban"
        )

        await self.bot.db.configure(guild.id, security_initialized=True)
        await _action_btn("refresh").callback(_make_inter(guild_owner))
        await _action_btn("reset_start").callback(_make_inter(guild_owner))
        self.assertTrue(panel.pending_reset)
        self.assertTrue((await self.bot.db.config(guild.id)).security_initialized)
        await _action_btn("reset_start").callback(_make_inter(guild_owner))
        cfg_after = await self.bot.db.config(guild.id)
        self.assertFalse(cfg_after.security_initialized)
        self.assertIsNone(cfg_after.security_verify_channel_id)

        # 7. Timeout disables controls but leaves OAuth link buttons clickable
        await _action_btn("tab:bots").callback(_make_inter(guild_owner))
        await panel.on_timeout()
        for item in panel.walk_children():
            if isinstance(item, discord.ui.Button) and item.url is not None:
                self.assertFalse(item.disabled)
            elif isinstance(
                item,
                (
                    discord.ui.Button,
                    discord.ui.Select,
                    discord.ui.RoleSelect,
                    discord.ui.ChannelSelect,
                ),
            ):
                self.assertTrue(item.disabled)

        # 8. /help integration under [Owner Server] with sec/secbot aliases
        self.assertNotIn("security", await help_cog._visible_commands(member_regular))
        owner_vis = await help_cog._visible_commands(guild_owner)
        self.assertEqual(owner_vis["security"].badge, "[Owner Server]")
        self.assertIn("sec", owner_vis["security"].aliases)

    async def test_security_verify_start_whitelist_categories_channels_and_post_setup_sync(
        self,
    ) -> None:
        from bot.cogs.security_verify import (
            EXEMPT_CHANNEL_TYPES,
            EXEMPT_SELECT_PLACEHOLDER,
            ROLE_SELECT_PLACEHOLDER,
            VERIFY_NAME,
            VERIFY_TOPIC,
            SecurityExemptChannelSelect,
            SecurityRoleSelect,
            SecurityStartView,
            SecurityVerify,
            SecurityWhitelistView,
            resolve_exempt_channel_ids,
        )

        guild = self.guild
        guild_owner = guild.get_member(99)
        member_regular = guild.get_member(41)
        role_member = guild.get_role(102)
        role_staff = guild.get_role(101)
        role_top = guild.get_role(109)
        assert (
            guild_owner is not None
            and member_regular is not None
            and role_member is not None
            and role_staff is not None
            and role_top is not None
        )
        role_top._permissions = discord.Permissions.all().value

        sec_bot = SimpleNamespace(
            db=self.bot.db,
            locks=self.bot.locks,
            settings=self.bot.settings,
            user=self.bot.user,
            application_id=500,
            guilds=[guild],
            oauth=SimpleNamespace(
                public_ready=AsyncMock(return_value=True),
                authorization_url=lambda gid, uid: (
                    f"https://example.com/oauth/{gid}/{uid}"
                ),
                restore_consent_text=lambda g: "Consent text",
                has_valid_verification=AsyncMock(return_value=False),
            ),
            add_view=MagicMock(),
            is_owner=AsyncMock(return_value=False),
        )
        cog = SecurityVerify(sec_bot)  # type: ignore[arg-type]

        def _make_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = sec_bot
            inter.guild = guild
            inter.user = user
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock()
            inter.response.send_message = AsyncMock()
            inter.response.edit_message = AsyncMock()
            inter.edit_original_response = AsyncMock()
            inter.delete_original_response = AsyncMock()
            inter.followup.send = AsyncMock()
            inter.is_expired.return_value = False
            return inter

        # 1. /start opens Components V2 SecurityStartView with Step 1 RoleSelect + Step 2 ChannelSelect
        open_inter = _make_inter(guild_owner)
        await cog.start.callback(cog, open_inter)
        start_view = open_inter.response.send_message.await_args.kwargs["view"]
        self.assertIsInstance(start_view, SecurityStartView)
        self.assertIsInstance(start_view, discord.ui.LayoutView)
        self.assertTrue(start_view.confirm.disabled)

        role_sel = next(
            item
            for item in start_view.walk_children()
            if isinstance(item, SecurityRoleSelect)
        )
        exempt_sel = next(
            item
            for item in start_view.walk_children()
            if isinstance(item, SecurityExemptChannelSelect)
        )
        self.assertEqual(role_sel.placeholder, ROLE_SELECT_PLACEHOLDER)
        self.assertEqual((role_sel.min_values, role_sel.max_values), (1, 1))
        self.assertEqual(exempt_sel.placeholder, EXEMPT_SELECT_PLACEHOLDER)
        self.assertEqual((exempt_sel.min_values, exempt_sel.max_values), (0, 25))
        self.assertEqual(tuple(exempt_sel.channel_types), EXEMPT_CHANNEL_TYPES)

        # Non-owner blocked from interacting with SecurityStartView
        with self.assertRaises(Problem):
            await start_view.interaction_check(_make_inter(member_regular))

        # Step 1 validation rejects @everyone, bot's top role, and staff/admin role
        await self.bot.db.configure(guild.id, staff_roles=[101])
        for bad_role in (guild.default_role, role_top, role_staff):
            with self.assertRaises(Problem):
                await start_view.select_role(_make_inter(guild_owner), bad_role)
        self.assertTrue(start_view.confirm.disabled)

        # Valid Member role enables Confirmation button & updates Live Selection Preview
        role_inter = _make_inter(guild_owner)
        await start_view.select_role(role_inter, role_member)
        self.assertFalse(start_view.confirm.disabled)
        self.assertEqual(start_view.role_id, role_member.id)
        self.assertIn(role_member.mention, start_view.selection.content)

        # 2. Build mock Categories and Channels to test category expansion & @everyone view_channel preservation
        def _make_channel(
            cid: int,
            name: str,
            *,
            is_category: bool = False,
            category_id: int | None = None,
            default_view: bool | None = None,
            children: list[MagicMock] | None = None,
        ) -> MagicMock:
            spec_cls = discord.CategoryChannel if is_category else discord.TextChannel
            ch = MagicMock(spec=spec_cls)
            ch.id = cid
            ch.name = name
            ch.mention = f"<#{cid}>"
            ch.guild = guild
            ch.type = (
                discord.ChannelType.category
                if is_category
                else discord.ChannelType.text
            )
            ch.category_id = category_id
            ch.topic = None
            ch.channels = list(children or [])
            overwrites: dict[object, discord.PermissionOverwrite] = {}
            if default_view is not None:
                overwrites[guild.default_role] = discord.PermissionOverwrite(
                    view_channel=default_view
                )
            ch.overwrites = overwrites

            def _edit(**kwargs: object) -> None:
                if "overwrites" in kwargs and isinstance(kwargs["overwrites"], dict):
                    ch.overwrites = kwargs["overwrites"]

            ch.edit = AsyncMock(side_effect=_edit)
            ch.permissions_for.side_effect = lambda target: discord.Permissions(
                view_channel=True,
                manage_roles=True,
                manage_channels=True,
            )
            return ch

        # Category 300 (whitelisted) has child 301 (#ticket, default_view=None) and child 302 (#staff-hidden, default_view=False)
        ch_ticket = _make_channel(301, "ticket", category_id=300, default_view=None)
        ch_staff_hidden = _make_channel(
            302, "staff-hidden", category_id=300, default_view=False
        )
        cat_support = _make_channel(
            300,
            "Hỗ trợ",
            is_category=True,
            default_view=None,
            children=[ch_ticket, ch_staff_hidden],
        )

        # Category 400 (NOT whitelisted) has child 401 (#rules, individually whitelisted) and child 402 (#general, NOT whitelisted)
        ch_rules = _make_channel(401, "rules", category_id=400, default_view=None)
        ch_general = _make_channel(402, "general", category_id=400, default_view=None)
        cat_community = _make_channel(
            400,
            "Cộng đồng",
            is_category=True,
            default_view=None,
            children=[ch_rules, ch_general],
        )

        all_channels = [
            cat_support,
            ch_ticket,
            ch_staff_hidden,
            cat_community,
            ch_rules,
            ch_general,
        ]
        channel_map = {c.id: c for c in all_channels}

        # Step 2: Owner selects Category 300 (📁 Hỗ trợ) and Channel 401 (#rules) in Whitelist ChannelSelect
        ex_inter = _make_inter(guild_owner)
        await start_view.select_exempt_channels(ex_inter, [cat_support, ch_rules])
        self.assertEqual(start_view.exempt_channel_ids, [300, 401])
        self.assertIn("📁 Hỗ trợ", start_view.selection.content)
        self.assertIn("#rules", start_view.selection.content)
        self.assertIn("<#401>", start_view.selection.content)

        # Verify resolve_exempt_channel_ids expands Category 300 -> includes 301 & 302 plus verify_channel 501
        expanded = resolve_exempt_channel_ids(
            all_channels, [300, 401], verify_channel_id=501
        )
        self.assertEqual(expanded, {300, 301, 302, 401, 501})

        # 3. Owner clicks Confirm ("🚀 Xác nhận & Kích hoạt Bảo mật")
        verify_ch = _make_channel(501, VERIFY_NAME)
        verify_ch.topic = VERIFY_TOPIC
        panel_msg = MagicMock()
        panel_msg.pinned = False
        panel_msg.pin = AsyncMock()

        async def _empty_history(limit: int = 25) -> AsyncIterator[MagicMock]:
            if False:
                yield panel_msg

        verify_ch.history = _empty_history
        verify_ch.send = AsyncMock(return_value=panel_msg)
        log_ch = _make_channel(502, "nhat-ky-xac-minh")

        orig_get_channel = guild.get_channel
        with (
            patch.object(
                discord.Guild,
                "get_channel",
                side_effect=lambda cid: channel_map.get(cid) or orig_get_channel(cid),
            ),
            patch.object(
                discord.Guild,
                "channels",
                property(lambda _: all_channels),
            ),
            patch.object(
                discord.Guild,
                "categories",
                property(lambda _: [cat_support, cat_community]),
            ),
            patch.object(
                discord.Guild,
                "fetch_channels",
                AsyncMock(side_effect=discord.InvalidData("Unknown channel type 20")),
            ),
            patch.object(
                discord.Guild,
                "create_text_channel",
                AsyncMock(side_effect=[verify_ch, log_ch]),
            ),
            patch.object(discord.Member, "remove_roles", AsyncMock()) as remove_roles,
            patch("bot.cogs.security_verify.asyncio.sleep", AsyncMock()),
        ):
            confirm_inter = _make_inter(guild_owner)
            confirm_inter.response.is_done.return_value = True
            await start_view.activate(confirm_inter)

            cfg = await self.bot.db.config(guild.id)
            self.assertTrue(cfg.security_initialized)
            self.assertEqual(cfg.security_member_role_id, role_member.id)
            self.assertEqual(cfg.security_exempt_channel_ids, [300, 401])
            self.assertEqual(cfg.security_verify_channel_id, 501)

            # Whitelisted Category 300, child 301 (#ticket), and whitelisted Channel 401 (#rules) have @everyone view_channel=True
            self.assertIs(cat_support.overwrites[guild.default_role].view_channel, True)
            self.assertIs(ch_ticket.overwrites[guild.default_role].view_channel, True)
            self.assertIs(ch_rules.overwrites[guild.default_role].view_channel, True)
            self.assertNotIn(role_member, ch_rules.overwrites)

            # Private child 302 (#staff-hidden) inside whitelisted Category 300 kept its explicit @everyone view_channel=False
            self.assertIs(
                ch_staff_hidden.overwrites[guild.default_role].view_channel, False
            )

            # Non-exempt Category 400 and Channel 402 (#general) are locked (@everyone False, Member Role True)
            self.assertIs(
                cat_community.overwrites[guild.default_role].view_channel, False
            )
            self.assertIs(cat_community.overwrites[role_member].view_channel, True)
            self.assertIs(ch_general.overwrites[guild.default_role].view_channel, False)
            self.assertIs(ch_general.overwrites[role_member].view_channel, True)

            # Existing member had Member role stripped & verification panel was posted + pinned
            remove_roles.assert_awaited()
            verify_ch.send.assert_awaited_once()
            panel_msg.pin.assert_awaited_once()

            # Completion embed lists verification channel and whitelisted categories/channels
            final_embed = confirm_inter.followup.send.await_args_list[-1].kwargs[
                "embed"
            ]
            self.assertIn("<#501>", final_embed.description)
            self.assertIn("📁 Hỗ trợ", final_embed.description)
            self.assertIn("#rules", final_embed.description)

            # One-time /start lock blocks running /start a second time
            second_start = _make_inter(guild_owner)
            await cog.start.callback(cog, second_start)
            warn_embed = second_start.response.send_message.await_args.kwargs["embed"]
            self.assertIn("một lần", warn_embed.description)

            # 4. Post-setup /security-whitelist command updates exemptions & syncs channel permissions live
            wl_open = _make_inter(guild_owner)
            await cog.security_whitelist.callback(cog, wl_open)
            wl_view = wl_open.response.send_message.await_args.kwargs["view"]
            self.assertIsInstance(wl_view, SecurityWhitelistView)
            self.assertEqual(wl_view.exempt_channel_ids, [300, 401])
            self.assertIn("📁 Hỗ trợ", wl_view.selection.content)

            # Owner updates whitelist to [402] (removes Category 300 & #rules 401, adds #general 402)
            wl_update_inter = _make_inter(guild_owner)
            await wl_view.select_exempt_channels(wl_update_inter, [ch_general])
            self.assertEqual(
                (await self.bot.db.config(guild.id)).security_exempt_channel_ids,
                [402],
            )
            # Newly whitelisted #general (402) is unlocked (@everyone view_channel=True)
            self.assertIs(ch_general.overwrites[guild.default_role].view_channel, True)
            # Removed Category 300, #ticket (301), and #rules (401) are now locked (@everyone view_channel=False)
            self.assertIs(
                cat_support.overwrites[guild.default_role].view_channel, False
            )
            self.assertIs(ch_ticket.overwrites[guild.default_role].view_channel, False)
            self.assertIs(ch_rules.overwrites[guild.default_role].view_channel, False)

            # Owner clicks Clear All button -> empties whitelist & locks #general (402)
            await wl_view.clear_all(_make_inter(guild_owner))
            self.assertEqual(
                (await self.bot.db.config(guild.id)).security_exempt_channel_ids,
                [],
            )
            self.assertIs(ch_general.overwrites[guild.default_role].view_channel, False)

        # 5. safe_guild_channels HTTP fallback ignores unknown channel types (e.g. type 20)
        from bot.utils.discord_io import safe_guild_channels

        fake_bot_http = SimpleNamespace(
            http=SimpleNamespace(
                get_all_guild_channels=AsyncMock(
                    return_value=[
                        {"id": "401", "type": 0},
                        {"id": "999999", "type": 20},
                    ]
                )
            )
        )
        with (
            patch.object(discord.Guild, "channels", property(lambda _: [])),
            patch.object(discord.Guild, "categories", property(lambda _: [])),
            patch.object(
                discord.Guild,
                "get_channel",
                side_effect=lambda cid: ch_rules if cid == 401 else None,
            ),
        ):
            resolved_channels = await safe_guild_channels(guild, fake_bot_http)
            self.assertEqual(resolved_channels, [ch_rules])

        # 6. Smart Existing-Channel Reuse (verify & log channels) + 24h HTTP 429 rate-limit handling
        existing_verify = _make_channel(601, "kênh-xác-minh", default_view=None)
        existing_verify.history = _empty_history
        existing_verify.send = AsyncMock(return_value=panel_msg)
        existing_log = _make_channel(602, "security-log", default_view=False)

        await self.bot.db.configure(
            guild.id,
            security_initialized=False,
            security_verify_channel_id=None,
            security_log_channel_id=None,
        )
        with (
            patch.object(
                discord.Guild,
                "channels",
                property(lambda _: [existing_verify, existing_log, ch_general]),
            ),
            patch.object(
                discord.Guild,
                "text_channels",
                property(lambda _: [existing_verify, existing_log, ch_general]),
            ),
            patch.object(discord.Guild, "categories", property(lambda _: [])),
            patch.object(
                discord.Guild,
                "create_text_channel",
                AsyncMock(
                    side_effect=AssertionError(
                        "Must reuse existing verify & log channels without creating new ones"
                    )
                ),
            ) as no_create,
            patch.object(discord.Member, "remove_roles", AsyncMock()),
            patch("bot.cogs.security_verify.asyncio.sleep", AsyncMock()),
        ):
            reused = await cog.finish_setup(guild, role_member)
            no_create.assert_not_awaited()
            self.assertEqual(reused.id, 601)
            self.assertIs(
                existing_verify.overwrites[guild.default_role].view_channel, True
            )
            self.assertIs(
                existing_verify.overwrites[guild.default_role].send_messages, False
            )
            cfg_reused = await self.bot.db.config(guild.id)
            self.assertEqual(cfg_reused.security_verify_channel_id, 601)
            self.assertEqual(cfg_reused.security_log_channel_id, 602)

        # Log channel HTTP 429 rate limit never fails /start when verify channel succeeds
        await self.bot.db.configure(
            guild.id,
            security_initialized=False,
            security_verify_channel_id=None,
            security_log_channel_id=None,
        )
        with (
            patch.object(discord.Guild, "channels", property(lambda _: [ch_general])),
            patch.object(
                discord.Guild, "text_channels", property(lambda _: [ch_general])
            ),
            patch.object(discord.Guild, "categories", property(lambda _: [])),
            patch.object(
                discord.Guild,
                "create_text_channel",
                AsyncMock(side_effect=[verify_ch, discord.RateLimited(86400.0)]),
            ),
            patch.object(discord.Member, "remove_roles", AsyncMock()),
            patch("bot.cogs.security_verify.asyncio.sleep", AsyncMock()),
        ):
            created_v = await cog.finish_setup(guild, role_member)
            self.assertEqual(created_v.id, 501)
            self.assertEqual(
                (await self.bot.db.config(guild.id)).security_verify_channel_id,
                501,
            )

        # Verify channel HTTP 429 (86400s) instructs owner to rename a spare channel to 'xác-minh' & resets security_initialized
        await self.bot.db.configure(
            guild.id,
            security_initialized=False,
            security_verify_channel_id=None,
            security_log_channel_id=None,
        )
        rl_view = SecurityStartView(cog, guild_owner.id)
        rl_view.role_id = role_member.id
        rl_inter = _make_inter(guild_owner)
        rl_inter.response.is_done.return_value = True
        with (
            patch.object(discord.Guild, "channels", property(lambda _: [ch_general])),
            patch.object(
                discord.Guild, "text_channels", property(lambda _: [ch_general])
            ),
            patch.object(discord.Guild, "categories", property(lambda _: [])),
            patch.object(
                discord.Guild,
                "create_text_channel",
                AsyncMock(side_effect=discord.RateLimited(86400.0)),
            ),
            patch("bot.cogs.security_verify.asyncio.sleep", AsyncMock()),
        ):
            await rl_view.activate(rl_inter)
            cfg_rl = await self.bot.db.config(guild.id)
            self.assertFalse(cfg_rl.security_initialized)
            self.assertIsNone(cfg_rl.security_verify_channel_id)
            rl_embed = rl_inter.followup.send.await_args_list[-1].kwargs["embed"]
            self.assertIn("xác-minh", rl_embed.description)
            self.assertIn("/start", rl_embed.description)

        # 7. OAuthServer._grant retries member.add_roles up to 3 times (1.0s, 2.0s) on 5xx and fails immediately on 403/404
        from bot.web.oauth_server import OAuthError, OAuthServer

        target_member = MagicMock(spec=discord.Member)
        target_member.id = 41
        target_member.pending = False
        target_member.roles = [guild.default_role]
        err_503 = discord.HTTPException(
            SimpleNamespace(status=503, reason="Service Unavailable"),
            "Service Unavailable",
        )
        err_502 = discord.HTTPException(
            SimpleNamespace(status=502, reason="Bad Gateway"),
            "Bad Gateway",
        )
        target_member.add_roles = AsyncMock(side_effect=[err_503, err_502, None])

        with (
            patch.object(
                discord.Guild,
                "fetch_member",
                AsyncMock(return_value=target_member),
            ),
            patch("bot.web.oauth_server.asyncio.sleep", AsyncMock()) as sleep_5xx,
        ):
            granted = await OAuthServer._grant(guild, 41, role_member)
            self.assertIs(granted, target_member)
            self.assertEqual(target_member.add_roles.await_count, 3)
            self.assertEqual(
                [call.args[0] for call in sleep_5xx.await_args_list],
                [1.0, 2.0],
            )

        # All 3 attempts fail with 503 -> sleeps 1.0s, 2.0s then raises OAuthError
        target_member.add_roles = AsyncMock(side_effect=[err_503, err_503, err_503])
        with (
            patch.object(
                discord.Guild,
                "fetch_member",
                AsyncMock(return_value=target_member),
            ),
            patch("bot.web.oauth_server.asyncio.sleep", AsyncMock()) as sleep_fail,
        ):
            with self.assertRaises(OAuthError):
                await OAuthServer._grant(guild, 41, role_member)
            self.assertEqual(target_member.add_roles.await_count, 3)
            self.assertEqual(
                [call.args[0] for call in sleep_fail.await_args_list],
                [1.0, 2.0],
            )

        # Non-transient 403 Forbidden fails immediately without sleeping or retrying
        err_403 = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"),
            "Missing Permissions",
        )
        target_member.add_roles = AsyncMock(side_effect=err_403)
        with (
            patch.object(
                discord.Guild,
                "fetch_member",
                AsyncMock(return_value=target_member),
            ),
            patch("bot.web.oauth_server.asyncio.sleep", AsyncMock()) as sleep_403,
        ):
            with self.assertRaises(OAuthError):
                await OAuthServer._grant(guild, 41, role_member)
            self.assertEqual(target_member.add_roles.await_count, 1)
            sleep_403.assert_not_awaited()

    async def test_auto_detect_missing_security_bot_and_invite_security_command(
        self,
    ) -> None:
        from bot.cogs.security import (
            INVITE_SECURITY_BUTTON_LABEL,
            MISSING_SECURITY_BOT_TITLE,
            build_security_bot_invite_url,
        )

        guild = self.guild
        security = self.bot.get_cog("Security")
        antiscam = self.bot.get_cog("Antiscam")
        quarantine = self.bot.get_cog("Quarantine")
        guild_owner = guild.get_member(99)
        member_regular = guild.get_member(41)
        assert (
            security is not None
            and antiscam is not None
            and quarantine is not None
            and guild_owner is not None
            and member_regular is not None
        )

        security_bot_id = 135792468013579246
        self.bot.settings = Settings(
            "offline",
            "!",
            "",
            "test",
            Path(":memory:"),
            None,
            owner_id=None,
            security_client_id=str(security_bot_id),
        )
        await self.bot.db.configure(guild.id, alerts=201, trap=201)

        expected_url = (
            f"https://discord.com/oauth2/authorize?client_id={security_bot_id}"
            f"&permissions=8&scope=bot%20applications.commands"
            f"&guild_id={guild.id}&disable_guild_select=true"
        )
        self.assertEqual(
            build_security_bot_invite_url(security_bot_id, guild.id),
            expected_url,
        )

        # 1. Anti-Scam & Quarantine strictly exempt MoonysSecurityBot
        companion = MagicMock(spec=discord.Member)
        companion.id = security_bot_id
        companion.name = "User99"
        companion.display_name = "User99"
        companion.global_name = None
        companion.bot = (
            False  # Even if bot flag were missing, system_bot_ids exempts it
        )
        companion.guild = guild
        companion.roles = [guild.default_role, guild.get_role(102)]
        companion.top_role = guild.get_role(102)
        companion.guild_permissions = discord.Permissions.none()

        scam_like_msg = block("free d1scord-nitro here @everyone")
        scam_like_msg.guild = guild
        scam_like_msg.author = companion
        scam_like_msg.channel = guild.get_channel(201)
        scam_like_msg.webhook_id = None
        scam_like_msg.delete = AsyncMock()
        await antiscam.on_message(scam_like_msg)
        scam_like_msg.delete.assert_not_awaited()
        self.assertFalse(await antiscam.check_impersonation(companion))
        with self.assertRaises(Problem) as q_err:
            await quarantine.open_case(companion, "test")
        self.assertEqual(q_err.exception.key, "quarantine.err.human_only")

        # 2. _ensure_security_bot_present when missing -> DMs guild.owner & OWNER_ID (914831312295165982) + posts to alerts channel
        owner_bot_user = MagicMock(spec=discord.User)
        owner_bot_user.id = 914831312295165982
        owner_bot_user.send = AsyncMock()

        forbidden = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "Cannot send messages"
        )
        with (
            patch.object(
                discord.Member, "send", AsyncMock(side_effect=forbidden)
            ) as owner_dm,
            patch.object(
                self.bot,
                "get_user",
                side_effect=lambda uid: (
                    owner_bot_user if uid == 914831312295165982 else None
                ),
            ),
            patch.object(discord.TextChannel, "send", AsyncMock()) as chan_send,
        ):
            present = await security._ensure_security_bot_present(guild)
            self.assertFalse(present)
            # Guild owner DM attempted (Forbidden caught gracefully) & OWNER_ID DM sent
            owner_dm.assert_awaited_once()
            owner_bot_user.send.assert_awaited_once()
            dm_embed = owner_bot_user.send.await_args.kwargs["embed"]
            dm_view = owner_bot_user.send.await_args.kwargs["view"]
            self.assertEqual(dm_embed.title, MISSING_SECURITY_BOT_TITLE)
            self.assertEqual(dm_view.children[0].label, INVITE_SECURITY_BUTTON_LABEL)
            self.assertEqual(dm_view.children[0].url, expected_url)

            # Alerts channel (201) also received the Embed + Link Button
            chan_send.assert_awaited_once()
            self.assertEqual(
                chan_send.await_args.kwargs["embed"].title,
                MISSING_SECURITY_BOT_TITLE,
            )
            self.assertEqual(
                chan_send.await_args.kwargs["view"].children[0].url,
                expected_url,
            )

        # When MoonysSecurityBot is already in guild -> does nothing and returns True
        with (
            patch.object(
                discord.Guild,
                "get_member",
                side_effect=lambda uid: companion if uid == security_bot_id else None,
            ),
            patch.object(discord.Member, "send", AsyncMock()) as owner_dm2,
            patch.object(discord.TextChannel, "send", AsyncMock()) as chan_send2,
        ):
            self.assertTrue(await security._ensure_security_bot_present(guild))
            owner_dm2.assert_not_awaited()
            chan_send2.assert_not_awaited()

        # 3. Trigger 1: on_ready waits 5s and runs _ensure_security_bot_present once per boot
        security._security_presence_checked = False
        with (
            patch("bot.cogs.security.asyncio.sleep", AsyncMock()) as sleep_mock,
            patch.object(
                security,
                "_ensure_security_bot_present",
                AsyncMock(return_value=True),
            ) as ensure_mock,
            patch.object(self.bot, "get_guild", return_value=guild),
        ):
            await security.on_ready()
            sleep_mock.assert_awaited_once_with(5)
            ensure_mock.assert_awaited_once_with(guild)
            # Second on_ready (reconnect) does not spam again
            await security.on_ready()
            self.assertEqual(ensure_mock.await_count, 1)

        # 4. Trigger 2: on_member_remove triggers _ensure_security_bot_present when companion leaves/is kicked
        with patch.object(
            security, "_ensure_security_bot_present", AsyncMock(return_value=False)
        ) as ensure_leave:
            await security.on_member_remove(companion)
            ensure_leave.assert_awaited_once_with(guild)

        # 5. Trigger 3: /invite-security command (@is_guild_owner())
        def _make_ctx(user: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = user
            ctx.interaction = None
            ctx.send = AsyncMock()
            return ctx

        with self.assertRaises(RankDenied):
            await security.invite_security.callback(security, _make_ctx(member_regular))

        # Missing -> replies ephemerally with 1-click invite link button
        missing_ctx = _make_ctx(guild_owner)
        with (
            patch.object(discord.Member, "send", AsyncMock()),
            patch.object(discord.TextChannel, "send", AsyncMock()),
        ):
            await security.invite_security.callback(security, missing_ctx)
        self.assertTrue(missing_ctx.send.await_args.kwargs["ephemeral"])
        self.assertEqual(
            missing_ctx.send.await_args.kwargs["embed"].title,
            MISSING_SECURITY_BOT_TITLE,
        )
        self.assertEqual(
            missing_ctx.send.await_args.kwargs["view"].children[0].url,
            expected_url,
        )

        # Present -> confirms Moonys Security is already active
        present_ctx = _make_ctx(guild_owner)
        orig_get_member = guild.get_member
        with patch.object(
            discord.Guild,
            "get_member",
            side_effect=lambda uid: (
                companion if uid == security_bot_id else orig_get_member(uid)
            ),
        ):
            await security.invite_security.callback(security, present_ctx)
        self.assertTrue(present_ctx.send.await_args.kwargs["ephemeral"])
        self.assertIn(
            "Đang Hoạt Động",
            present_ctx.send.await_args.kwargs["embed"].title,
        )

    async def test_birthday_commands_scheduler_leap_year_role_cleanup_and_v2_config(
        self,
    ) -> None:
        from dataclasses import replace as dc_replace

        from bot.database.models import UserBirthday
        from bot.main import _prefix_variants
        from bot.ui.birthday_v2 import (
            BirthdayActionButton,
            BirthdayChannelSelect,
            BirthdayConfigView,
            BirthdayMessageModal,
            BirthdayRewardScheduleModal,
            BirthdayRoleSelect,
        )
        from bot.utils.birthday_helper import (
            build_birthday_celebration_payload,
            zodiac_sign,
        )

        guild = self.guild
        birthday_cog = self.bot.get_cog("Birthday")
        self.assertIsNotNone(birthday_cog)
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_a = guild.get_member(41)
        member_b = guild.get_member(42)
        bot_member = guild.get_member(500)
        bday_role = guild.get_role(103)
        announce_channel = guild.get_channel(201)

        # 1. Verify hybrid aliases and compact 'm' prefix resolution
        self.assertIn("m", _prefix_variants("m!"))
        for alias, expected_name in (
            ("bd", "birthday"),
            ("checkbd", "birthday"),
            ("bdset", "birthday-set"),
            ("setbirthday", "birthday-set"),
            ("sinhnhat", "birthday-set"),
            ("bdlist", "birthday-list"),
            ("upcomingbd", "birthday-list"),
            ("bdremove", "birthday-remove"),
            ("delbd", "birthday-remove"),
            ("bdconfig", "birthday-config"),
            ("cfgbirthday", "birthday-config"),
        ):
            cmd = self.bot.get_command(alias)
            self.assertIsNotNone(cmd, f"Missing alias {alias}")
            self.assertEqual(cmd.name, expected_name)

        # Controllable UTC clock (starts 2025-02-28 01:59 UTC = 2025-02-28 08:59 UTC+7)
        now_box = [datetime(2025, 2, 28, 1, 59, 0, tzinfo=UTC)]
        birthday_cog.clock = lambda: now_box[0]

        def _make_ctx(user: discord.Member, *, slash: bool = False) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = user
            ctx.send = AsyncMock(return_value=MagicMock(edit=AsyncMock()))
            if slash:
                inter = MagicMock(spec=discord.Interaction)
                inter.client = self.bot
                inter.guild = guild
                inter.user = user
                inter.response.is_done.return_value = False
                inter.response.defer = AsyncMock()
                inter.edit_original_response = AsyncMock(
                    return_value=MagicMock(edit=AsyncMock())
                )
                ctx.interaction = inter
            else:
                ctx.interaction = None
            return ctx

        def _make_inter(user: discord.Member) -> MagicMock:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = guild
            inter.user = user
            inter.response.is_done.return_value = False
            inter.response.edit_message = AsyncMock()
            inter.response.send_modal = AsyncMock()
            inter.edit_original_response = AsyncMock()
            return inter

        # 2. /birthday-config Components V2 panel: owner-only, selects, modals, toggle, test (no coin)
        with self.assertRaises(RankDenied):
            await birthday_cog.birthday_config.callback(
                birthday_cog, _make_ctx(member_a, slash=True)
            )

        cfg_ctx = _make_ctx(guild_owner, slash=True)
        await birthday_cog.birthday_config.callback(birthday_cog, cfg_ctx)
        panel = cfg_ctx.interaction.edit_original_response.await_args.kwargs["view"]
        self.assertIsInstance(panel, BirthdayConfigView)
        self.assertLessEqual(len(list(panel.walk_children())), 40)
        self.assertEqual(
            panel.to_components()[0]["type"], discord.ComponentType.container.value
        )

        # Reject @everyone as birthday role, accept assignable role 103
        with self.assertRaises(Problem):
            await panel.set_role(_make_inter(guild_owner), guild.default_role)
        role_inter = _make_inter(guild_owner)
        await panel.set_role(role_inter, bday_role)
        panel = role_inter.response.edit_message.await_args.kwargs["view"]
        self.assertEqual(
            (await self.bot.db.config(guild.id)).birthday.birthday_role_id, 103
        )

        # Select announcement channel 201
        ch_inter = _make_inter(guild_owner)
        await panel.set_channel(ch_inter, announce_channel.id)
        panel = ch_inter.response.edit_message.await_args.kwargs["view"]
        self.assertEqual((await self.bot.db.config(guild.id)).birthday.channel_id, 201)

        # Verify ChannelSelect & RoleSelect items exist inside Container
        self.assertTrue(
            any(isinstance(c, BirthdayChannelSelect) for c in panel.walk_children())
        )
        self.assertTrue(
            any(isinstance(c, BirthdayRoleSelect) for c in panel.walk_children())
        )

        def _panel_btn(
            current_panel: BirthdayConfigView, action: str
        ) -> BirthdayActionButton:
            for item in current_panel.walk_children():
                if isinstance(item, BirthdayActionButton) and item.action == action:
                    return item
            raise AssertionError(f"Missing BirthdayActionButton({action})")

        # Toggle enabled off -> on
        tog_inter = _make_inter(guild_owner)
        await _panel_btn(panel, "toggle").callback(tog_inter)
        panel = tog_inter.response.edit_message.await_args.kwargs["view"]
        self.assertFalse((await self.bot.db.config(guild.id)).birthday.enabled)
        tog_inter2 = _make_inter(guild_owner)
        await _panel_btn(panel, "toggle").callback(tog_inter2)
        panel = tog_inter2.response.edit_message.await_args.kwargs["view"]
        self.assertTrue((await self.bot.db.config(guild.id)).birthday.enabled)

        # Open & submit Reward/Schedule Modal (reward=6500, hour=9, ping=no)
        rm_inter = _make_inter(guild_owner)
        await _panel_btn(panel, "reward").callback(rm_inter)
        rm_modal = rm_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(rm_modal, BirthdayRewardScheduleModal)

        rm_modal.reward_input._value = "6500"
        rm_modal.hour_input._value = "25"
        rm_modal.ping_input._value = "no"
        with self.assertRaises(Problem):
            await rm_modal.on_submit(_make_inter(guild_owner))

        rm_modal.hour_input._value = "9"
        rm_modal.ping_input._value = "maybe"
        with self.assertRaises(Problem):
            await rm_modal.on_submit(_make_inter(guild_owner))

        rm_modal.ping_input._value = "no"
        rm_submit_inter = _make_inter(guild_owner)
        await rm_modal.on_submit(rm_submit_inter)
        panel = rm_submit_inter.response.edit_message.await_args.kwargs["view"]
        bd_cfg = (await self.bot.db.config(guild.id)).birthday
        self.assertEqual(bd_cfg.reward_mooncoin, 6500)
        self.assertEqual(bd_cfg.announce_hour, 9)
        self.assertFalse(bd_cfg.ping_everyone)

        # Open & submit Message/Banner Modal
        mm_inter = _make_inter(guild_owner)
        await _panel_btn(panel, "message").callback(mm_inter)
        mm_modal = mm_inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(mm_modal, BirthdayMessageModal)
        mm_modal.outside_input._value = "🎂 CMSN {user} tại {server}!"
        mm_modal.title_input._value = "🎉 HPBD {username}!"
        mm_modal.desc_input._value = (
            "Chúc {user} vui vẻ! {age_text}\nQuà: +{reward} MoonCoin"
        )
        mm_modal.color_input._value = "#FFB7C5"
        mm_modal.banner_input._value = "https://cdn.example.com/party.gif"
        mm_submit_inter = _make_inter(guild_owner)
        await mm_modal.on_submit(mm_submit_inter)
        panel = mm_submit_inter.response.edit_message.await_args.kwargs["view"]
        bd_cfg = (await self.bot.db.config(guild.id)).birthday
        self.assertEqual(bd_cfg.embed_banner_url, "https://cdn.example.com/party.gif")

        # Test send button: posts preview embed to channel 201 WITHOUT crediting MoonCoin
        owner_bal_before = (
            await self.bot.db.get(UserEconomy, guild.id, guild_owner.id)
        ).balance
        test_inter = _make_inter(guild_owner)
        fake_sent = MagicMock(jump_url="https://discord.com/channels/100/201/999")
        with patch.object(
            discord.TextChannel, "send", AsyncMock(return_value=fake_sent)
        ) as test_send:
            await _panel_btn(panel, "test").callback(test_inter)
            test_send.assert_awaited_once()
            sent_embed = test_send.await_args.kwargs["embed"]
            self.assertIn("HPBD", sent_embed.title)
            self.assertEqual(sent_embed.image.url, "https://cdn.example.com/party.gif")
            self.assertIn("6,500", sent_embed.description)
        panel = test_inter.response.edit_message.await_args.kwargs["view"]
        owner_bal_after = (
            await self.bot.db.get(UserEconomy, guild.id, guild_owner.id)
        ).balance
        self.assertEqual(owner_bal_before, owner_bal_after)

        # Panel timeout disables controls
        await panel.on_timeout()
        self.assertTrue(
            all(
                c.disabled
                for c in panel.walk_children()
                if isinstance(
                    c,
                    (
                        discord.ui.Button,
                        discord.ui.ChannelSelect,
                        discord.ui.RoleSelect,
                    ),
                )
            )
        )

        # 3. /birthday-set validation & leap-year Feb 29 registration
        with self.assertRaises(Problem):
            await birthday_cog.birthday_set.callback(
                birthday_cog, _make_ctx(member_a), 31, 2, None
            )
        with self.assertRaises(Problem):
            await birthday_cog.birthday_set.callback(
                birthday_cog, _make_ctx(member_a), 10, 5, 1940
            )
        with self.assertRaises(Problem):
            await birthday_cog.birthday_set.callback(
                birthday_cog, _make_ctx(member_a), 10, 5, 2023
            )

        # Member A registers leap-year birthday 29/02/2000 (turning 25 on 2025-02-28!)
        set_a_ctx = _make_ctx(member_a)
        await birthday_cog.birthday_set.callback(birthday_cog, set_a_ctx, 29, 2, 2000)
        set_embed = set_a_ctx.send.await_args.kwargs["embed"]
        self.assertIn("29/02/2000", set_embed.description)
        self.assertIn("Song Ngư", set_embed.description)
        self.assertIn("6,500", set_embed.description)
        self.assertIn("<@&103>", set_embed.description)
        self.assertIn("<t:", set_embed.description)

        # Member B registers 15/03 without birth year
        await birthday_cog.birthday_set.callback(
            birthday_cog, _make_ctx(member_b), 15, 3, None
        )

        # 4. /birthday [user] lookup, zodiac, age & bot rejection
        with self.assertRaises(Problem):
            await birthday_cog.birthday_info.callback(
                birthday_cog, _make_ctx(member_a), bot_member
            )
        info_ctx = _make_ctx(member_b)
        await birthday_cog.birthday_info.callback(birthday_cog, info_ctx, member_a)
        info_embed = info_ctx.send.await_args.kwargs["embed"]
        self.assertIn("29/02/2000", info_embed.description)
        self.assertIn("Song Ngư", info_embed.description)
        self.assertIn("**25** tuổi", info_embed.description)
        self.assertEqual(zodiac_sign(20, 1, "vi"), "♒ Bảo Bình")
        self.assertEqual(zodiac_sign(20, 1, "en"), "♒ Aquarius")
        ev_text, _, ev_allowed = build_birthday_celebration_payload(
            guild,
            member_a,
            dc_replace(bd_cfg, ping_everyone=True),
            age=25,
            lang="vi",
        )
        self.assertTrue(ev_text.startswith("@everyone "))
        self.assertTrue(ev_allowed.everyone)

        # 5. /birthday-list caps at 10 sorted by nearest upcoming date
        for extra_uid in range(501, 511):
            await self.bot.db.save_user_birthday(
                UserBirthday(guild_id=guild.id, id=extra_uid, day=1, month=12)
            )
        list_ctx = _make_ctx(member_a)
        await birthday_cog.birthday_list.callback(birthday_cog, list_ctx)
        list_embed = list_ctx.send.await_args.kwargs["embed"]
        self.assertIn("10/12", list_embed.description)
        # Member A (today = Feb 28 celebrating Feb 29) is ranked #1
        first_line = list_embed.description.splitlines()[0]
        self.assertIn(f"<@{member_a.id}>", first_line)
        self.assertIn("Hôm nay", first_line)
        # Remove extra dummy rows so scheduler test stays clean
        for extra_uid in range(501, 511):
            await self.bot.db.delete_user_birthday(guild.id, extra_uid)

        # 6. Automated Scheduler: announce_hour gate, leap-year Feb 28 trigger, coin + role + embed + idempotency
        with (
            patch.object(Moonys, "guilds", property(lambda _: [guild])),
            patch.object(self.bot, "get_guild", return_value=guild),
            patch.object(discord.Member, "add_roles", AsyncMock()) as add_roles_mock,
            patch.object(discord.TextChannel, "send", AsyncMock()) as chan_send_mock,
        ):
            # At 08:59 UTC+7 (< announce_hour=9), nothing triggers yet
            self.assertEqual(await birthday_cog.process_birthdays(), 0)
            add_roles_mock.assert_not_awaited()
            chan_send_mock.assert_not_awaited()

            # Advance to 2025-02-28 02:00 UTC = 09:00 UTC+7 -> triggers for Member A (Feb 29)!
            now_box[0] = datetime(2025, 2, 28, 2, 0, 0, tzinfo=UTC)
            self.assertEqual(await birthday_cog.process_birthdays(), 1)
            add_roles_mock.assert_awaited_once()
            self.assertEqual(add_roles_mock.await_args.args[0].id, 103)
            chan_send_mock.assert_awaited_once()
            sent_content = chan_send_mock.await_args.kwargs["content"]
            sent_embed = chan_send_mock.await_args.kwargs["embed"]
            sent_allowed = chan_send_mock.await_args.kwargs["allowed_mentions"]
            self.assertIn(member_a.mention, sent_content)
            self.assertNotIn("@everyone", sent_content)
            self.assertFalse(sent_allowed.everyone)
            self.assertIn("Chính thức tròn **25** tuổi", sent_embed.description)
            self.assertIn("6,500", sent_embed.description)
            self.assertEqual(sent_embed.image.url, "https://cdn.example.com/party.gif")

            # Verify MoonCoin wallet credited & active_birthday_role_until set to +24h
            wallet_a = await self.bot.db.get(UserEconomy, guild.id, member_a.id)
            self.assertEqual(wallet_a.balance, 6500)
            rec_a = await self.bot.db.user_birthday(guild.id, member_a.id)
            self.assertEqual(rec_a.last_celebrated_year, 2025)
            self.assertEqual(
                rec_a.active_birthday_role_until,
                int(now_box[0].timestamp()) + 86400,
            )

            # Second scheduler tick same year is strictly idempotent
            self.assertEqual(await birthday_cog.process_birthdays(), 0)
            self.assertEqual(
                (await self.bot.db.get(UserEconomy, guild.id, member_a.id)).balance,
                6500,
            )

            # Anti-farming: editing birthday after celebrating in 2025 preserves last_celebrated_year=2025
            await birthday_cog.birthday_set.callback(
                birthday_cog, _make_ctx(member_a), 1, 3, 2000
            )
            rec_after_edit = await self.bot.db.user_birthday(guild.id, member_a.id)
            self.assertEqual(rec_after_edit.last_celebrated_year, 2025)
            now_box[0] = datetime(2025, 3, 1, 2, 0, 0, tzinfo=UTC)
            self.assertEqual(await birthday_cog.process_birthdays(), 0)

        # 7. 24-Hour Birthday Role Expiry Cleanup (now_box[0] is +24h = 2025-03-01 02:00 UTC)
        member_a._roles.add(103)
        with (
            patch.object(self.bot, "get_guild", return_value=guild),
            patch.object(discord.Member, "remove_roles", AsyncMock()) as remove_mock,
        ):
            self.assertEqual(await birthday_cog.cleanup_expired_roles(), 1)
            remove_mock.assert_awaited_once()
            self.assertEqual(remove_mock.await_args.args[0].id, 103)
            rec_cleaned = await self.bot.db.user_birthday(guild.id, member_a.id)
            self.assertIsNone(rec_cleaned.active_birthday_role_until)

        # 8. /birthday-remove deletes DB record & strips active birthday role
        member_b._roles.add(103)
        rm_b_ctx = _make_ctx(member_b)
        with patch.object(discord.Member, "remove_roles", AsyncMock()) as rm_role_b:
            await birthday_cog.birthday_remove.callback(birthday_cog, rm_b_ctx)
            rm_role_b.assert_awaited_once()
            self.assertEqual(rm_role_b.await_args.args[0].id, 103)
        self.assertIsNone(await self.bot.db.user_birthday(guild.id, member_b.id))
        self.assertIn("<@&103>", rm_b_ctx.send.await_args.kwargs["embed"].description)

        # Removing again reports missing cleanly
        rm_b_again = _make_ctx(member_b)
        await birthday_cog.birthday_remove.callback(birthday_cog, rm_b_again)
        self.assertIn(
            "chưa đăng ký", rm_b_again.send.await_args.kwargs["embed"].description
        )

        # 9. /help visibility: regular members see user birthday commands only; Owner sees /birthday-config
        reg_help_ctx = _make_ctx(member_a)
        reg_help_ctx.channel = announce_channel
        await help_cog.help_command.callback(help_cog, reg_help_ctx, None)
        reg_view = reg_help_ctx.send.await_args.kwargs["view"]
        reg_select = reg_view.children[0]
        reg_select._values = ["utility"]
        reg_inter = _make_inter(member_a)
        reg_inter.message = reg_view.message
        await reg_select.callback(reg_inter)
        reg_util_embed = reg_inter.response.edit_message.await_args.kwargs["embed"]
        for user_cmd in (
            "birthday",
            "birthday-set",
            "birthday-list",
            "birthday-remove",
        ):
            self.assertIn(f"`/{user_cmd}`", reg_util_embed.description)
        self.assertNotIn("`/birthday-config`", reg_util_embed.description)

        owner_help_ctx = _make_ctx(guild_owner)
        owner_help_ctx.channel = announce_channel
        await help_cog.help_command.callback(help_cog, owner_help_ctx, None)
        owner_view = owner_help_ctx.send.await_args.kwargs["view"]
        owner_select = owner_view.children[0]
        owner_select._values = ["utility"]
        owner_inter = _make_inter(guild_owner)
        owner_inter.message = owner_view.message
        await owner_select.callback(owner_inter)
        owner_util_embed = owner_inter.response.edit_message.await_args.kwargs["embed"]
        self.assertIn("`/birthday-config`", owner_util_embed.description)
        self.assertIn("[Owner Server]", owner_util_embed.description)

    async def test_emoji_and_sticker_stealer_commands_batch_reply_slots_and_help(
        self,
    ) -> None:
        from bot.cogs.emoji_stealer import (
            BATCH_STEAL_DELAY_SECONDS,
            EMOJI_MAX_BYTES,
            STICKER_MAX_BYTES,
            detect_image_format,
            download_bounded_asset,
            parse_custom_emojis,
            sanitize_emoji_name,
            sanitize_sticker_name,
        )

        guild = self.guild
        stealer = self.bot.get_cog("EmojiStealer")
        self.assertIsNotNone(stealer)
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_regular = guild.get_member(41)
        channel = guild.get_channel(201)

        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        gif_bytes = b"GIF89a" + b"\x00" * 64

        # 1. Helper unit tests: name sanitization, emoji parsing, format detection & bounded download
        self.assertEqual(sanitize_emoji_name("  My Cute-Emoji!!  "), "My_Cute_Emoji")
        self.assertEqual(sanitize_emoji_name("!!!"), "moonys_emoji")
        self.assertEqual(sanitize_emoji_name("a"), "moonys_emoji")
        self.assertEqual(len(sanitize_emoji_name("x" * 50)), 32)
        self.assertEqual(sanitize_sticker_name("✨✨"), "moonys_sticker")
        self.assertEqual(len(sanitize_sticker_name("y" * 50)), 30)

        parsed = parse_custom_emojis(
            "<:pepe_hi:123456789012345678> <a:dance:223456789012345678> <:pepe_hi:123456789012345678>"
        )
        self.assertEqual(len(parsed), 2)
        self.assertFalse(parsed[0].animated)
        self.assertEqual(
            parsed[0].url, "https://cdn.discordapp.com/emojis/123456789012345678.png"
        )
        self.assertTrue(parsed[1].animated)
        self.assertEqual(
            parsed[1].url, "https://cdn.discordapp.com/emojis/223456789012345678.gif"
        )
        self.assertEqual(detect_image_format(png_bytes), "png")
        self.assertEqual(detect_image_format(gif_bytes), "gif")
        self.assertIsNone(detect_image_format(b"<html>not an image</html>"))

        # Bounded download rejects > 256 KB and non-image payloads
        class _FakeResp:
            def __init__(
                self, status: int, body: bytes, headers: dict[str, str] | None = None
            ) -> None:
                self.status = status
                self._body = body
                self.headers = headers or {}
                self.content = self

            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *_: object) -> None:
                return None

            async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
                for i in range(0, len(self._body), size):
                    yield self._body[i : i + size]

        fake_session = MagicMock()
        fake_session.closed = False
        fake_session.get = MagicMock(
            return_value=_FakeResp(200, b"\x89PNG\r\n\x1a\n" + b"a" * EMOJI_MAX_BYTES)
        )
        with self.assertRaises(Problem) as too_big:
            await download_bounded_asset(
                fake_session,
                "https://cdn.example.com/big.png",
                max_bytes=EMOJI_MAX_BYTES,
            )
        self.assertEqual(too_big.exception.key, "steal.err.file_too_large")

        fake_session.get = MagicMock(return_value=_FakeResp(200, b"<html>nope</html>"))
        with self.assertRaises(Problem) as bad_img:
            await download_bounded_asset(
                fake_session, "https://cdn.example.com/x.png", max_bytes=EMOJI_MAX_BYTES
            )
        self.assertEqual(bad_img.exception.key, "steal.err.invalid_image")

        # 2. Aliases & compact prefix checks
        for alias, expected in (
            ("steal", "steal"),
            ("cuopemoji", "steal"),
            ("addemoji", "steal"),
            ("stealemoji", "steal"),
            ("steal-sticker", "steal-sticker"),
            ("stealsticker", "steal-sticker"),
            ("cuopsticker", "steal-sticker"),
            ("addsticker", "steal-sticker"),
        ):
            cmd = self.bot.get_command(alias)
            self.assertIsNotNone(cmd, f"Missing alias {alias}")
            self.assertEqual(cmd.name, expected)

        def _make_ctx(
            user: discord.Member,
            *,
            content: str = "",
            attachments: list[Any] | None = None,
            reference: Any = None,
            slash: bool = False,
        ) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = user
            ctx.channel = channel
            ctx.send = AsyncMock(return_value=MagicMock(edit=AsyncMock()))
            msg = MagicMock(spec=discord.Message)
            msg.content = content
            msg.attachments = attachments or []
            msg.reference = reference
            ctx.message = msg
            if slash:
                inter = MagicMock(spec=discord.Interaction)
                inter.client = self.bot
                inter.guild = guild
                inter.user = user
                inter.response.is_done.return_value = False
                inter.response.defer = AsyncMock()
                inter.followup.send = AsyncMock()
                ctx.interaction = inter
            else:
                ctx.interaction = None
            return ctx

        # 3. Permission guard: regular user denied; bot missing manage_emojis_and_stickers denied
        with self.assertRaises(Problem) as no_user_perm:
            await stealer.steal.callback(stealer, _make_ctx(member_regular))
        self.assertEqual(no_user_perm.exception.key, "steal.err.user_permission")

        with self.assertRaises(Problem) as no_bot_perm:
            await stealer.steal.callback(stealer, _make_ctx(guild_owner))
        self.assertEqual(no_bot_perm.exception.key, "steal.err.bot_permission")

        # Grant bot manage_emojis_and_stickers on role 109 (Moonys)
        bot_role = guild.get_role(109)
        bot_role._permissions = discord.Permissions(
            manage_emojis_and_stickers=True
        ).value

        # 4. Mode 3: No args and no reply sends ephemeral Vietnamese 3-mode guide
        guide_ctx = _make_ctx(guild_owner, slash=True)
        await stealer.steal.callback(stealer, guide_ctx)
        self.assertTrue(guide_ctx.send.await_args.kwargs["ephemeral"])
        guide_embed = guide_ctx.send.await_args.kwargs["embed"]
        self.assertIn("3 cách", guide_embed.description)

        # 5. Mode 1a: Batch steal custom emojis (static + animated) with 0.35s pacing
        def _make_created_emoji(name: str, eid: int, animated: bool) -> MagicMock:
            em = MagicMock(spec=discord.Emoji)
            em.id = eid
            em.name = name
            em.animated = animated
            em.url = f"https://cdn.discordapp.com/emojis/{eid}.{'gif' if animated else 'png'}"
            em.__str__.return_value = f"<{'a' if animated else ''}:{name}:{eid}>"
            return em

        batch_resp_map = {
            "https://cdn.discordapp.com/emojis/111111111111111111.png": png_bytes,
            "https://cdn.discordapp.com/emojis/222222222222222222.gif": gif_bytes,
        }
        fake_session.get = MagicMock(
            side_effect=lambda url: _FakeResp(200, batch_resp_map[url])
        )
        created_seq = [
            _make_created_emoji("pepe_hi", 9001, False),
            _make_created_emoji("party_cat", 9002, True),
        ]
        batch_ctx = _make_ctx(
            guild_owner,
            content="msteal <:pepe_hi:111111111111111111> <a:party_cat:222222222222222222>",
        )
        with (
            patch.object(
                stealer, "_http_session", AsyncMock(return_value=fake_session)
            ),
            patch.object(
                discord.Guild, "create_custom_emoji", AsyncMock(side_effect=created_seq)
            ) as create_em_mock,
            patch("bot.cogs.emoji_stealer.asyncio.sleep", AsyncMock()) as sleep_mock,
        ):
            await stealer.steal.callback(
                stealer,
                batch_ctx,
                "<:pepe_hi:111111111111111111>",
                "<a:party_cat:222222222222222222>",
            )
            self.assertEqual(create_em_mock.await_count, 2)
            sleep_mock.assert_awaited_once_with(BATCH_STEAL_DELAY_SECONDS)

        batch_embed = batch_ctx.send.await_args.kwargs["embed"]
        self.assertIn("2 Emoji", batch_embed.title)
        self.assertIn(":pepe_hi:", batch_embed.description)
        self.assertIn(":party_cat:", batch_embed.description)
        self.assertIn("9001", batch_embed.description)
        self.assertIn("9002", batch_embed.description)
        self.assertEqual(
            batch_embed.thumbnail.url,
            "https://cdn.discordapp.com/emojis/9001.png",
        )

        # 6. Mode 1b: Direct attachment upload & 256 KB guard
        big_att = MagicMock(spec=discord.Attachment)
        big_att.size = EMOJI_MAX_BYTES + 10
        big_att.filename = "huge.png"
        big_att.content_type = "image/png"
        with self.assertRaises(Problem) as att_big:
            await stealer.steal.callback(
                stealer, _make_ctx(guild_owner), None, "huge", big_att
            )
        self.assertEqual(att_big.exception.key, "steal.err.file_too_large")

        ok_att = MagicMock(spec=discord.Attachment)
        ok_att.size = len(png_bytes)
        ok_att.filename = "cool-cat.png"
        ok_att.content_type = "image/png"
        ok_att.read = AsyncMock(return_value=png_bytes)
        att_ctx = _make_ctx(guild_owner, attachments=[ok_att])
        with patch.object(
            discord.Guild,
            "create_custom_emoji",
            AsyncMock(return_value=_make_created_emoji("my_cat", 9003, False)),
        ) as create_att_em:
            await stealer.steal.callback(stealer, att_ctx, "my cat!")
            self.assertEqual(create_att_em.await_args.kwargs["name"], "my_cat")

        # 7. Slot limit guard: static emoji slots full blocks static steal, allows animated
        fake_static = [MagicMock(animated=False) for _ in range(50)]
        with (
            patch.object(
                discord.Guild, "emojis", property(lambda _: tuple(fake_static))
            ),
            patch.object(discord.Guild, "emoji_limit", property(lambda _: 50)),
        ):
            with self.assertRaises(Problem) as full_err:
                await stealer.steal.callback(
                    stealer,
                    _make_ctx(guild_owner),
                    "<:pepe_hi:111111111111111111>",
                )
            self.assertEqual(full_err.exception.key, "steal.err.emoji_slots_full")

            # Animated emoji still works because animated slots are 0/50
            anim_ctx = _make_ctx(guild_owner)
            with (
                patch.object(
                    stealer, "_http_session", AsyncMock(return_value=fake_session)
                ),
                patch.object(
                    discord.Guild,
                    "create_custom_emoji",
                    AsyncMock(
                        return_value=_make_created_emoji("party_cat", 9004, True)
                    ),
                ),
            ):
                await stealer.steal.callback(
                    stealer, anim_ctx, "<a:party_cat:222222222222222222>"
                )
            self.assertIn("1 Emoji", anim_ctx.send.await_args.kwargs["embed"].title)

        # 8. Mode 2: Reply reference auto-delegates stickers to Sticker Stealer & handles Lottie warning
        lottie_sticker = MagicMock(spec=discord.StickerItem)
        lottie_sticker.name = "wumpus_wave"
        lottie_sticker.format = discord.StickerFormatType.lottie
        lottie_sticker.url = "https://cdn.discordapp.com/stickers/1.json"

        ref_lottie = MagicMock(spec=discord.Message)
        ref_lottie.stickers = [lottie_sticker]
        ref_lottie.content = ""
        ref_lottie.attachments = []

        ref_ptr = MagicMock(spec=discord.MessageReference)
        ref_ptr.resolved = None
        ref_ptr.message_id = 777001

        lottie_ctx = _make_ctx(guild_owner, reference=ref_ptr)
        with (
            patch.object(
                discord.TextChannel,
                "fetch_message",
                AsyncMock(return_value=ref_lottie),
            ),
            patch.object(discord.Guild, "create_sticker", AsyncMock()) as no_create_st,
        ):
            await stealer.steal.callback(stealer, lottie_ctx)
            no_create_st.assert_not_awaited()
        lottie_embed = lottie_ctx.send.await_args.kwargs["embed"]
        self.assertIn("Lottie", lottie_embed.title)

        # Valid PNG sticker in reply -> /steal auto-delegates and creates server sticker!
        png_sticker = MagicMock(spec=discord.StickerItem)
        png_sticker.name = "Cute Cat!"
        png_sticker.format = discord.StickerFormatType.png
        png_sticker.url = "https://cdn.discordapp.com/stickers/555.png"

        ref_png = MagicMock(spec=discord.Message)
        ref_png.stickers = [png_sticker]
        ref_png.content = ""
        ref_png.attachments = []

        created_sticker = MagicMock(spec=discord.GuildSticker)
        created_sticker.id = 888111
        created_sticker.name = "Cute_Cat"
        created_sticker.url = "https://cdn.discordapp.com/stickers/888111.png"

        fake_session.get = MagicMock(return_value=_FakeResp(200, png_bytes))
        reply_st_ctx = _make_ctx(guild_owner, reference=ref_ptr)
        with (
            patch.object(
                discord.TextChannel,
                "fetch_message",
                AsyncMock(return_value=ref_png),
            ),
            patch.object(
                stealer, "_http_session", AsyncMock(return_value=fake_session)
            ),
            patch.object(
                discord.Guild,
                "create_sticker",
                AsyncMock(return_value=created_sticker),
            ) as create_st_mock,
            patch.object(discord.Guild, "stickers", property(lambda _: ())),
            patch.object(discord.Guild, "sticker_limit", property(lambda _: 5)),
        ):
            await stealer.steal.callback(stealer, reply_st_ctx)
            create_st_mock.assert_awaited_once()
            self.assertEqual(create_st_mock.await_args.kwargs["name"], "Cute_Cat")
            self.assertEqual(create_st_mock.await_args.kwargs["emoji"], "✨")
        st_embed = reply_st_ctx.send.await_args.kwargs["embed"]
        self.assertIn("1 Sticker", st_embed.title)
        self.assertIn("1/5", st_embed.description)
        self.assertEqual(st_embed.image.url, created_sticker.url)

        # 9. /steal-sticker with attachment & full sticker slots guard
        st_att = MagicMock(spec=discord.Attachment)
        st_att.size = len(png_bytes)
        st_att.filename = "moon_badge.png"
        st_att.content_type = "image/png"
        st_att.read = AsyncMock(return_value=png_bytes)

        st_cmd_ctx = _make_ctx(guild_owner, slash=True)
        with (
            patch.object(
                discord.Guild,
                "create_sticker",
                AsyncMock(return_value=created_sticker),
            ) as create_st_cmd,
            patch.object(discord.Guild, "stickers", property(lambda _: ())),
            patch.object(discord.Guild, "sticker_limit", property(lambda _: 5)),
        ):
            await stealer.steal_sticker.callback(
                stealer, st_cmd_ctx, "Moon Sticker!", "🌙", st_att
            )
            self.assertEqual(create_st_cmd.await_args.kwargs["name"], "Moon_Sticker")
            self.assertEqual(create_st_cmd.await_args.kwargs["emoji"], "🌙")

        # Oversized sticker attachment (> 512 KB) rejected
        huge_st_att = MagicMock(spec=discord.Attachment)
        huge_st_att.size = STICKER_MAX_BYTES + 1
        huge_st_att.filename = "huge.png"
        huge_st_att.content_type = "image/png"
        with (
            patch.object(discord.Guild, "stickers", property(lambda _: ())),
            patch.object(discord.Guild, "sticker_limit", property(lambda _: 5)),
            self.assertRaises(Problem) as huge_st_err,
        ):
            await stealer.steal_sticker.callback(
                stealer, _make_ctx(guild_owner), "big", "✨", huge_st_att
            )
        self.assertEqual(huge_st_err.exception.key, "steal.err.file_too_large")

        # Full sticker slots blocks /steal-sticker
        with (
            patch.object(
                discord.Guild,
                "stickers",
                property(lambda _: tuple(MagicMock() for _ in range(5))),
            ),
            patch.object(discord.Guild, "sticker_limit", property(lambda _: 5)),
            self.assertRaises(Problem) as st_full_err,
        ):
            await stealer.steal_sticker.callback(
                stealer, _make_ctx(guild_owner), "new_one", "✨", st_att
            )
        self.assertEqual(st_full_err.exception.key, "steal.err.sticker_slots_full")

        # 10. /help integration: hidden from regular members, visible to Owner with localized permission
        reg_help = _make_ctx(member_regular)
        await help_cog.help_command.callback(help_cog, reg_help, None)
        reg_view = reg_help.send.await_args.kwargs["view"]
        reg_sel = reg_view.children[0]
        reg_sel._values = ["utility"]
        reg_inter = MagicMock(spec=discord.Interaction)
        reg_inter.user = member_regular
        reg_inter.message = reg_view.message
        reg_inter.response.edit_message = AsyncMock()
        await reg_sel.callback(reg_inter)
        reg_desc = reg_inter.response.edit_message.await_args.kwargs[
            "embed"
        ].description
        self.assertNotIn("`/steal`", reg_desc)
        self.assertNotIn("`/steal-sticker`", reg_desc)

        owner_detail = _make_ctx(guild_owner)
        await help_cog.help_command.callback(help_cog, owner_detail, "steal")
        detail_embed = owner_detail.send.await_args.kwargs["embed"]
        self.assertIn("Quản lý Emoji & Sticker", detail_embed.description)
        self.assertIn("cuopemoji", detail_embed.description)

    async def test_voice_teleport_and_tpall_permissions_hierarchy_prefix_and_help(
        self,
    ) -> None:
        from bot.cogs.moderation import VOICE_TPALL_DELAY_SECONDS

        guild = self.guild
        mod_cog = self.bot.get_cog("Moderation")
        help_cog = self.bot.get_cog("Help")
        guild_owner = guild.get_member(99)
        member_a = guild.get_member(41)
        member_b = guild.get_member(42)
        text_ch = guild.get_channel(201)

        # Create two voice channels for testing
        vc_a = MagicMock(spec=discord.VoiceChannel)
        vc_a.id = 801
        vc_a.name = "Phòng Chung"
        vc_a.mention = "<#801>"
        vc_a.guild = guild
        vc_a.members = [member_a, member_b]
        vc_a.permissions_for = MagicMock(
            return_value=discord.Permissions(connect=True, move_members=True)
        )

        vc_b = MagicMock(spec=discord.VoiceChannel)
        vc_b.id = 802
        vc_b.name = "Phòng Họp"
        vc_b.mention = "<#802>"
        vc_b.guild = guild
        vc_b.members = [guild_owner]
        vc_b.permissions_for = MagicMock(
            return_value=discord.Permissions(connect=True, move_members=True)
        )

        # 1. Verify aliases & compact prefix registration
        for alias, expected in (
            ("teleport", "teleport"),
            ("tp", "teleport"),
            ("move", "teleport"),
            ("dichchuyen", "teleport"),
            ("tpall", "tpall"),
            ("teleportall", "tpall"),
            ("moveall", "tpall"),
        ):
            cmd = self.bot.get_command(alias)
            self.assertIsNotNone(cmd, f"Missing alias {alias}")
            self.assertEqual(cmd.name, expected)

        def _make_ctx(user: discord.Member, *, slash: bool = False) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = user
            ctx.channel = text_ch
            ctx.send = AsyncMock(return_value=MagicMock(edit=AsyncMock()))
            ctx.interaction = None
            if slash:
                inter = MagicMock(spec=discord.Interaction)
                inter.client = self.bot
                inter.guild = guild
                inter.user = user
                inter.response.is_done.return_value = False
                inter.response.defer = AsyncMock()
                ctx.interaction = inter
            return ctx

        # 2. Permission guards: user without move_members rejected; bot without move_members rejected
        with self.assertRaises(Problem) as no_user:
            await mod_cog.teleport.callback(mod_cog, _make_ctx(member_a), vc_b)
        self.assertEqual(no_user.exception.key, "voice_tp.err.user_permission")

        with self.assertRaises(Problem) as no_bot:
            await mod_cog.teleport.callback(mod_cog, _make_ctx(guild_owner), vc_b)
        self.assertEqual(no_bot.exception.key, "voice_tp.err.bot_guild_permission")

        # Grant bot move_members on role 109 and member_a move_members on role 102
        guild.get_role(109)._permissions = discord.Permissions(
            move_members=True, connect=True
        ).value
        guild.get_role(102)._permissions = discord.Permissions(move_members=True).value

        # Bot missing connect/move_members on destination channel rejected
        vc_locked = MagicMock(spec=discord.VoiceChannel)
        vc_locked.id = 803
        vc_locked.mention = "<#803>"
        vc_locked.permissions_for = MagicMock(
            return_value=discord.Permissions(connect=False, move_members=True)
        )
        with self.assertRaises(Problem) as locked_err:
            await mod_cog.teleport.callback(mod_cog, _make_ctx(guild_owner), vc_locked)
        self.assertEqual(
            locked_err.exception.key, "voice_tp.err.bot_channel_permission"
        )

        # 3. Hierarchy guard: non-owner cannot move guild.owner or OWNER_ID (914831312295165982)
        bot_owner_member = MagicMock(spec=discord.Member)
        bot_owner_member.id = 914831312295165982
        bot_owner_member.mention = "<@914831312295165982>"
        bot_owner_member.voice = SimpleNamespace(channel=vc_a)

        with self.assertRaises(Problem) as owner_prot:
            await mod_cog.teleport.callback(
                mod_cog, _make_ctx(member_a), vc_a, guild_owner
            )
        self.assertEqual(owner_prot.exception.key, "voice_tp.err.protected_owner")

        with self.assertRaises(Problem) as bot_owner_prot:
            await mod_cog.teleport.callback(
                mod_cog, _make_ctx(member_a), vc_b, bot_owner_member
            )
        self.assertEqual(bot_owner_prot.exception.key, "voice_tp.err.protected_owner")

        # 4. Voice state validation & all 4 /teleport invocation modes
        with (
            patch.object(discord.Member, "voice", property(lambda m: None)),
            self.assertRaises(Problem) as not_in_vc,
        ):
            await mod_cog.teleport.callback(mod_cog, _make_ctx(member_a), vc_b)
        self.assertEqual(not_in_vc.exception.key, "voice_tp.err.self_not_in_voice")

        voice_map = {
            member_a.id: SimpleNamespace(channel=vc_a),
            member_b.id: SimpleNamespace(channel=vc_b),
            guild_owner.id: SimpleNamespace(channel=vc_b),
        }
        orig_get_ch = guild.get_channel
        with (
            patch.object(
                discord.Member,
                "voice",
                property(lambda m: voice_map.get(m.id)),
            ),
            patch.object(
                discord.Guild,
                "get_channel",
                side_effect=lambda cid: (
                    vc_a if cid == 801 else vc_b if cid == 802 else orig_get_ch(cid)
                ),
            ),
            patch.object(
                discord.Guild, "voice_channels", property(lambda _: [vc_a, vc_b])
            ),
            patch.object(discord.Member, "move_to", AsyncMock()) as move_mock,
        ):
            # 4a. `mtp #voice` -> self teleport to destination channel
            ctx_self = _make_ctx(member_a)
            await mod_cog.teleport.callback(mod_cog, ctx_self, vc_b)
            move_mock.assert_awaited_once()
            self.assertEqual(move_mock.await_args.args[0], vc_b)
            self.assertIn(
                "<#801>", ctx_self.send.await_args.kwargs["embed"].description
            )
            self.assertIn(
                "<#802>", ctx_self.send.await_args.kwargs["embed"].description
            )
            move_mock.reset_mock()

            # 4b. `mtp @User` -> self teleport into @User's current voice channel (vc_b)
            ctx_to_user = _make_ctx(member_a)
            await mod_cog.teleport.callback(mod_cog, ctx_to_user, None, member_b)
            move_mock.assert_awaited_once()
            self.assertEqual(move_mock.await_args.args[0], vc_b)
            move_mock.reset_mock()

            # 4c. `mtp @User #voice lý do` (reversed prefix order resolved cleanly)
            ctx_rev = _make_ctx(guild_owner)
            await mod_cog.teleport.callback(
                mod_cog, ctx_rev, None, member_a, reason="<#802> họp gấp"
            )
            move_mock.assert_awaited_once()
            self.assertEqual(move_mock.await_args.args[0], vc_b)
            self.assertIn("họp gấp", move_mock.await_args.kwargs["reason"])
            move_mock.reset_mock()

            # 4d. Already in target channel -> informational notice, no move_to call
            ctx_same = _make_ctx(member_a)
            await mod_cog.teleport.callback(mod_cog, ctx_same, vc_a)
            move_mock.assert_not_awaited()
            self.assertIn(
                "đã ở sẵn", ctx_same.send.await_args.kwargs["embed"].description
            )

            # 5. /tpall moves all non-protected members with 0.25s pacing
            vc_a.members = [member_a, member_b, guild_owner]
            tpall_ctx = _make_ctx(member_a)
            with patch("bot.cogs.moderation.asyncio.sleep", AsyncMock()) as tp_sleep:
                await mod_cog.tpall.callback(mod_cog, tpall_ctx, vc_b, None)
                # member_a and member_b moved; guild_owner skipped (protected from non-owner)
                self.assertEqual(move_mock.await_count, 2)
                tp_sleep.assert_awaited_once_with(VOICE_TPALL_DELAY_SECONDS)
            tpall_embed = tpall_ctx.send.await_args.kwargs["embed"]
            self.assertIn("2/3", tpall_embed.description)
            self.assertIn("**1**", tpall_embed.description)

            # Same channel rejected
            with self.assertRaises(Problem) as same_err:
                await mod_cog.tpall.callback(mod_cog, _make_ctx(member_a), vc_a, vc_a)
            self.assertEqual(same_err.exception.key, "voice_tp.err.same_channel")

        # 6. /help integration: visible to member_a (has move_members) with localized label, hidden without it
        mod_detail = _make_ctx(member_a)
        await help_cog.help_command.callback(help_cog, mod_detail, "teleport")
        self.assertIn(
            "Di chuyển Thành viên Voice",
            mod_detail.send.await_args.kwargs["embed"].description,
        )
        guild.get_role(102)._permissions = 0

    async def test_server_migration_whitelist_upgraded_pull_and_migrate_notice(
        self,
    ) -> None:
        from time import time as now_ts

        from bot.cogs.security_verify import (
            PULL_PACE_SECONDS,
            PullView,
            SecurityVerify,
        )
        from bot.config import ALLOWED_GUILD_ID, ALLOWED_GUILD_IDS
        from bot.database.models import VerifiedMemberToken
        from bot.security_bot import MoonysSecurityBot
        from bot.utils.guild_guard import (
            ADMIN_CONTACT_ID,
            MIGRATE_NOTICE_BUTTON_LABEL,
            handle_primary_guild_join,
            handle_secondary_guild_join,
            is_allowed_guild,
            normalize_discord_invite_url,
        )
        from bot.utils.guild_guard import (
            ALLOWED_GUILD_ID as GUARD_GUILD_ID,
        )
        from bot.utils.guild_guard import (
            ALLOWED_GUILD_IDS as GUARD_ALLOWED_IDS,
        )
        from bot.web.discord_oauth import OAuthTokens

        # 1. Hardcoded official server ID is strictly 1363104385135153192 (no legacy ID)
        self.assertEqual(ALLOWED_GUILD_ID, 1363104385135153192)
        self.assertEqual(GUARD_GUILD_ID, 1363104385135153192)
        self.assertEqual(ALLOWED_GUILD_IDS, frozenset({1363104385135153192}))
        self.assertEqual(GUARD_ALLOWED_IDS, {1363104385135153192})
        self.assertTrue(is_allowed_guild(1363104385135153192))
        self.assertFalse(is_allowed_guild(999999999999999999))
        # Even if DEV_GUILD_ID is stale in .env, target_guild_id stays locked to 1363104385135153192
        stale_settings = Settings("t", "m!", "", "db", Path(":memory:"), 777777)
        self.assertEqual(stale_settings.target_guild_id, 1363104385135153192)

        # Startup sync gracefully survives 403 Missing Access (e.g. bot not yet re-invited)
        missing_access = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"),
            {"code": 50001, "message": "Missing Access"},
        )
        with patch.object(
            self.bot, "sync_target_guild", AsyncMock(side_effect=missing_access)
        ):
            await self.bot._try_sync_target_guild()
        self.assertFalse(self.bot._target_guild_synced)

        # Official guild 1363104385135153192 is always allowed and triggers auto-sync on join
        official_fake = MagicMock(spec=discord.Guild)
        official_fake.id = 1363104385135153192
        official_fake.owner_id = 345770274320285697
        official_fake.leave = AsyncMock()
        with patch.object(
            self.bot,
            "sync_target_guild",
            AsyncMock(return_value=(1363104385135153192, [])),
        ) as official_sync:
            await handle_primary_guild_join(self.bot, official_fake)
            await handle_secondary_guild_join(self.bot, official_fake)
            official_fake.leave.assert_not_awaited()
            self.assertEqual(official_sync.await_count, 2)
        self.assertTrue(self.bot._target_guild_synced)

        # Owner BOT (914831312295165982) can invite BOTH bots to any external server freely
        async def _owner_audit_logs(*_: Any, **__: Any) -> AsyncIterator[Any]:
            yield SimpleNamespace(
                target=SimpleNamespace(id=self.bot.user.id),
                user=SimpleNamespace(id=ADMIN_CONTACT_ID, name="siloneedsleep"),
            )

        external_owner_invited = MagicMock(spec=discord.Guild)
        external_owner_invited.id = 888777666555444333
        external_owner_invited.name = "Any External Guild"
        external_owner_invited.owner_id = 345770274320285697
        external_owner_invited.members = []
        external_owner_invited.channels = []
        external_owner_invited.roles = []
        external_owner_invited.icon = None
        external_owner_invited.leave = AsyncMock()
        external_owner_invited.audit_logs = MagicMock(
            side_effect=lambda *a, **kw: _owner_audit_logs(*a, **kw)
        )
        with patch.object(
            self.bot.tree, "sync", AsyncMock(return_value=[])
        ) as ext_sync:
            await handle_primary_guild_join(self.bot, external_owner_invited)
            await handle_secondary_guild_join(self.bot, external_owner_invited)
            external_owner_invited.leave.assert_not_awaited()
            self.assertEqual(ext_sync.await_count, 2)

        # External server owned directly by Owner BOT is also always allowed
        owner_owned_guild = MagicMock(spec=discord.Guild)
        owner_owned_guild.id = 777666555444333222
        owner_owned_guild.owner_id = ADMIN_CONTACT_ID
        owner_owned_guild.leave = AsyncMock()
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await handle_primary_guild_join(self.bot, owner_owned_guild)
            await handle_secondary_guild_join(self.bot, owner_owned_guild)
            owner_owned_guild.leave.assert_not_awaited()

        # Stranger inviting Moonys to an unauthorized server still triggers leave
        async def _stranger_audit_logs(*_: Any, **__: Any) -> AsyncIterator[Any]:
            yield SimpleNamespace(
                target=SimpleNamespace(id=self.bot.user.id),
                user=SimpleNamespace(id=123456789, name="stranger"),
            )

        stranger_guild = MagicMock(spec=discord.Guild)
        stranger_guild.id = 666555444333222111
        stranger_guild.name = "Stranger Guild"
        stranger_guild.owner_id = 123456789
        stranger_guild.member_count = 10
        stranger_guild.members = []
        stranger_guild.icon = None
        stranger_guild.get_member = MagicMock(return_value=None)
        stranger_guild.leave = AsyncMock()
        stranger_guild.audit_logs = MagicMock(
            side_effect=lambda *a, **kw: _stranger_audit_logs(*a, **kw)
        )
        with (
            patch(
                "bot.utils.guild_guard.dispatch_guild_telemetry", AsyncMock()
            ) as telemetry_mock,
            patch.object(self.bot, "fetch_user", AsyncMock(return_value=None)),
        ):
            await handle_primary_guild_join(self.bot, stranger_guild)
            telemetry_mock.assert_awaited_once()
            stranger_guild.leave.assert_awaited_once()

        # 2. Invite URL normalization & /migrate-notice on MoonysBot
        self.assertEqual(
            normalize_discord_invite_url("discord.gg/moonys"),
            "https://discord.gg/moonys",
        )
        with self.assertRaises(Problem):
            normalize_discord_invite_url("https://evil.example.com/phish")

        guild = self.guild
        sec_cog = self.bot.get_cog("Security")
        guild_owner = guild.get_member(99)
        member_regular = guild.get_member(41)
        announce_ch = guild.get_channel(201)

        def _make_ctx(user: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = user
            ctx.channel = announce_ch
            ctx.interaction = None
            ctx.send = AsyncMock()
            return ctx

        with self.assertRaises(RankDenied):
            await sec_cog.migrate_notice.callback(
                sec_cog, _make_ctx(member_regular), "https://discord.gg/moonys-new"
            )

        owner_ctx = _make_ctx(guild_owner)
        fake_posted = MagicMock(jump_url="https://discord.com/channels/100/201/888")
        with patch.object(
            discord.TextChannel, "send", AsyncMock(return_value=fake_posted)
        ) as notice_send:
            await sec_cog.migrate_notice.callback(
                sec_cog, owner_ctx, "discord.gg/moonys-new", announce_ch
            )
            notice_send.assert_awaited_once()
            n_embed = notice_send.await_args.kwargs["embed"]
            n_view = notice_send.await_args.kwargs["view"]
            self.assertIn("Thông Báo Chuyển Nhà", n_embed.title)
            self.assertEqual(n_view.children[0].label, MIGRATE_NOTICE_BUTTON_LABEL)
            self.assertEqual(n_view.children[0].url, "https://discord.gg/moonys-new")

        # 3. Upgraded /pull on MoonysSecurityBot: cross-server refresh + roles payload + 5-user progress + Stop button
        sec_settings = Settings(
            "main-token",
            "m!",
            "",
            "test",
            Path(":memory:"),
            None,
            owner_id=99,
            security_bot_token="sec-token",
            security_client_id="500",
            security_client_secret="super-secret-value-for-testing-123456",
        )
        sec_bot = MoonysSecurityBot(sec_settings, self.bot.db, self.bot.locks)
        self.addAsyncCleanup(sec_bot.close)
        sec_verify = SecurityVerify(sec_bot)

        # Store 7 verified members from a previous server:
        # - user 41 is ALREADY in new guild
        # - users 701..706 are NOT yet in new guild; user 701 has expired token (needs refresh!)
        now_int = int(now_ts())
        for uid, exp_offset in (
            (41, 3600),
            (701, 30),  # <= now + 60 -> triggers automatic refresh!
            (702, 3600),
            (703, 3600),
            (704, 3600),
            (705, 3600),
            (706, 3600),
        ):
            rec = VerifiedMemberToken(
                user_id=uid,
                username=f"u{uid}",
                access_token=sec_bot.oauth._encrypt(f"access-{uid}"),
                refresh_token=sec_bot.oauth._encrypt(f"refresh-{uid}"),
                expires_at=now_int + exp_offset,
                verified_at=now_int - 100 + uid,
                source_guild_id=111222333444555666,
                restore_guild_id=None,
            )
            await self.bot.db.save_verified_member(rec)

        guild.get_role(109)._permissions = discord.Permissions(
            create_instant_invite=True, manage_roles=True
        ).value
        member_role = guild.get_role(102)

        fake_oauth_client = MagicMock()
        fake_oauth_client.tokens = AsyncMock(
            return_value=OAuthTokens("fresh-access-701", "fresh-refresh-701", 604800)
        )
        join_calls: list[tuple[int, str, list[int] | None]] = []

        async def _fake_join(
            bot_token: str,
            guild_id: int,
            user_id: int,
            access_token: str,
            stop: Any,
            before_request: Any,
            *,
            role_ids: Any = None,
        ) -> bool:
            before_request()
            join_calls.append((user_id, access_token, list(role_ids or ())))
            if user_id == 704:
                from bot.web.discord_oauth import OAuthError

                raise OAuthError("revoked", status=400, revoked=True)
            return True

        fake_oauth_client.join = AsyncMock(side_effect=_fake_join)
        sec_bot.oauth._client = fake_oauth_client

        progress_msg = MagicMock(spec=discord.Message)
        progress_msg.jump_url = "https://discord.com/channels/100/201/777"
        progress_msg.edit = AsyncMock()

        pull_inter = MagicMock(spec=discord.Interaction)
        pull_inter.client = sec_bot
        pull_inter.guild = guild
        pull_inter.user = guild_owner
        pull_inter.channel = announce_ch
        pull_inter.response.is_done.return_value = False
        pull_inter.response.defer = AsyncMock()
        pull_inter.edit_original_response = AsyncMock(return_value=progress_msg)

        with (
            patch.object(
                discord.TextChannel, "send", AsyncMock(return_value=progress_msg)
            ) as prog_send,
            patch("bot.cogs.security_verify.wait_with_stop", AsyncMock()) as pace_wait,
        ):
            await sec_verify.pull.callback(sec_verify, pull_inter, member_role, None)
            # 6 pending users -> 5 pacing waits of 1.1s
            self.assertEqual(pace_wait.await_count, 5)
            self.assertEqual(pace_wait.await_args_list[0].args[0], PULL_PACE_SECONDS)
            # Initial PullView has 'Dừng kéo mem' button
            sent_view = prog_send.await_args.kwargs["view"]
            self.assertIsInstance(sent_view, PullView)
            self.assertEqual(sent_view.children[0].label, "Dừng kéo mem")

        # Expired token 701 was refreshed and persisted, and all joins passed roles=[102]
        fake_oauth_client.tokens.assert_awaited_once()
        refreshed_db = await self.bot.db.verified_member(701)
        self.assertEqual(
            sec_bot.oauth._decrypt(refreshed_db.access_token), "fresh-access-701"
        )
        self.assertEqual(len(join_calls), 6)
        self.assertTrue(all(rids == [102] for _, _, rids in join_calls))
        # Live progress edited at user #5 AND finalized at end (2 edits)
        self.assertEqual(progress_msg.edit.await_count, 2)
        final_embed = progress_msg.edit.await_args_list[-1].kwargs["embed"]
        self.assertIn("Đã chuyển sang nhà mới:** **5**", final_embed.description)
        self.assertIn("Đã có sẵn trong server:** **1**", final_embed.description)
        self.assertIn("Token hết hạn / User chặn:** **1**", final_embed.description)
        self.assertIn("Còn lại trong hàng đợi:** **0**", final_embed.description)

        # /migrate-notice on MoonysSecurityBot works too
        sec_notice_inter = MagicMock(spec=discord.Interaction)
        sec_notice_inter.client = sec_bot
        sec_notice_inter.guild = guild
        sec_notice_inter.user = guild_owner
        sec_notice_inter.channel = announce_ch
        sec_notice_inter.response.is_done.return_value = False
        sec_notice_inter.response.send_message = AsyncMock()
        with patch.object(
            discord.TextChannel, "send", AsyncMock(return_value=fake_posted)
        ) as sec_n_send:
            await sec_verify.migrate_notice.callback(
                sec_verify,
                sec_notice_inter,
                "https://discord.gg/moonys-v2",
                announce_ch,
            )
            sec_n_send.assert_awaited_once()
            self.assertEqual(
                sec_n_send.await_args.kwargs["view"].children[0].label,
                MIGRATE_NOTICE_BUTTON_LABEL,
            )

    async def test_aio_clones_and_auto_activates_security_verify_and_pulls_with_role(
        self,
    ) -> None:
        from time import time as now_ts
        from urllib.parse import parse_qs, urlsplit

        from bot.cogs.security_verify import SecurityVerify
        from bot.database.models import (
            AutoResponderRule,
            ServerFrameBackup,
            VerifiedMemberToken,
        )
        from bot.security_bot import MoonysSecurityBot
        from bot.services.migration import (
            TEMP_ANCHOR_CHANNEL_NAME,
            VERIFY_PANEL_CUSTOM_ID,
            rebuild_server_frame,
        )
        from bot.utils.guild_guard import ALLOWED_GUILD_IDS, is_allowed_guild
        from bot.web.discord_oauth import OAuthTokens

        source_guild_id = 555000111
        target_guild = self.guild  # guild.id = 100
        guild_owner = target_guild.get_member(99)
        member_regular = target_guild.get_member(41)
        mig_cog = self.bot.get_cog("Migration")
        self.assertIsNotNone(mig_cog)
        aio_group = self.bot.tree.get_command("aio")
        self.assertIsInstance(aio_group, discord.app_commands.Group)
        self.assertEqual({c.name for c in aio_group.commands}, {"backup", "restore"})

        # Configure Owner BOT = 777 so @is_bot_owner() rejects regular & guild_owner
        self.bot.settings = Settings(
            "offline", "m!", "", "test", Path(":memory:"), None, owner_id=777
        )
        bot_owner = MagicMock(spec=discord.Member)
        bot_owner.id = 777
        bot_owner.mention = "<@777>"
        bot_owner.guild = target_guild
        bot_owner.guild_permissions = discord.Permissions.none()
        bot_owner.send = AsyncMock()

        def _make_ctx(user: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = target_guild
            ctx.author = user
            ctx.interaction = None
            ctx.send = AsyncMock()
            return ctx

        # 1. @is_bot_owner() guard: both regular member & guild_owner are denied
        for denied in (member_regular, guild_owner):
            with self.assertRaises(RankDenied) as err:
                await mig_cog.aio_backup.callback(mig_cog, _make_ctx(denied), None)
            self.assertEqual(err.exception.rank, "Owner BOT")
            with self.assertRaises(RankDenied) as err2:
                await mig_cog.aio_restore.callback(
                    mig_cog, _make_ctx(denied), str(target_guild.id)
                )
            self.assertEqual(err2.exception.rank, "Owner BOT")

        # 2. /aio backup captures live source guild + configs into persistent ServerFrameBackup
        await self.bot.db.configure(
            source_guild_id,
            logs=7002,
            security_initialized=True,
            security_member_role_id=9001,
            security_verify_channel_id=7001,
            security_log_channel_id=7002,
            security_exempt_channel_ids=[8001, 7003],
        )
        await self.bot.db.save_autoresponder_rule(
            AutoResponderRule(
                rule_id="ar1",
                guild_id=source_guild_id,
                trigger="hello",
                response_text="Xin chào!",
                allowed_channel_ids=[7003],
            )
        )

        src_default_role = MagicMock(spec=discord.Role)
        src_default_role.id = source_guild_id
        src_default_role.name = "@everyone"
        src_default_role.position = 0
        src_default_role.permissions = discord.Permissions(
            view_channel=True, send_messages=True
        )
        src_default_role.is_default.return_value = True
        src_default_role.managed = False

        src_member_role = MagicMock(spec=discord.Role)
        src_member_role.id = 9001
        src_member_role.name = "Member Chính Thức"
        src_member_role.position = 1
        src_member_role.color = discord.Colour(0x42966A)
        src_member_role.permissions = discord.Permissions.none()
        src_member_role.hoist = False
        src_member_role.mentionable = False
        src_member_role.is_default.return_value = False
        src_member_role.managed = False

        src_cat = MagicMock(spec=discord.CategoryChannel)
        src_cat.id = 8001
        src_cat.name = "Thông Tin"
        src_cat.position = 0
        src_cat.overwrites = {}

        def _make_src_ch(cid: int, name: str, pos: int) -> MagicMock:
            ch = MagicMock(spec=discord.TextChannel)
            ch.id = cid
            ch.name = name
            ch.position = pos
            ch.type = discord.ChannelType.text
            ch.is_news.return_value = False
            ch.category = src_cat
            ch.topic = f"Topic {name}"
            ch.slowmode_delay = 0
            ch.nsfw = False
            ch.overwrites = {
                src_member_role: discord.PermissionOverwrite(view_channel=True)
            }
            return ch

        src_ch_verify = _make_src_ch(7001, "✅・xác-minh", 0)
        src_ch_log = _make_src_ch(7002, "nhật-ký-bảo-mật", 1)
        src_ch_rules = _make_src_ch(7003, "rules", 2)

        source_guild_mock = MagicMock(spec=discord.Guild)
        source_guild_mock.id = source_guild_id
        source_guild_mock.name = "Old Moonys"
        source_guild_mock.default_role = src_default_role
        source_guild_mock.roles = [src_default_role, src_member_role]
        source_guild_mock.categories = [src_cat]
        source_guild_mock.channels = [src_cat, src_ch_verify, src_ch_log, src_ch_rules]
        source_guild_mock.verification_level = discord.VerificationLevel.medium
        source_guild_mock.explicit_content_filter = discord.ContentFilter.all_members
        source_guild_mock.icon = None
        source_guild_mock.banner = None

        bkp_ctx = _make_ctx(bot_owner)
        with patch.object(
            self.bot,
            "get_guild",
            side_effect=lambda gid: (
                source_guild_mock if gid == source_guild_id else None
            ),
        ):
            await mig_cog.aio_backup.callback(mig_cog, bkp_ctx, str(source_guild_id))
        bkp_embed = bkp_ctx.send.await_args.kwargs["embed"]
        self.assertIn("Old Moonys", bkp_embed.description)
        saved_frame = await self.bot.db.server_frame_backup("latest")
        self.assertIsNotNone(saved_frame)
        self.assertEqual(saved_frame.source_guild_id, source_guild_id)
        self.assertEqual(len(saved_frame.roles), 1)
        self.assertEqual(len(saved_frame.channels), 3)

        # 3. Prepare Wipe + Rebuild mocks on target_guild (source_guild is now OFFLINE -> uses saved DB frame!)
        old_target_ch = MagicMock(spec=discord.TextChannel)
        old_target_ch.id = 201
        old_target_ch.name = "old-chat"
        old_target_ch.delete = AsyncMock()

        old_target_cat = MagicMock(spec=discord.CategoryChannel)
        old_target_cat.id = 200
        old_target_cat.name = "Old Cat"
        old_target_cat.delete = AsyncMock()

        anchor_msg = MagicMock(spec=discord.Message)
        anchor_msg.edit = AsyncMock()
        anchor_ch = MagicMock(spec=discord.TextChannel)
        anchor_ch.id = 9999
        anchor_ch.name = TEMP_ANCHOR_CHANNEL_NAME
        anchor_ch.send = AsyncMock(return_value=anchor_msg)
        anchor_ch.delete = AsyncMock()

        new_member_role = MagicMock(spec=discord.Role)
        new_member_role.id = 9101
        new_member_role.name = "Member Chính Thức"
        new_member_role.mention = "<@&9101>"
        new_member_role.permissions = discord.Permissions.none()
        new_member_role.is_default.return_value = False
        new_member_role.managed = False
        new_member_role.is_assignable.return_value = True
        new_member_role.__lt__ = lambda self_, other: True

        new_cat = MagicMock(spec=discord.CategoryChannel)
        new_cat.id = 8101
        new_cat.name = "Thông Tin"

        async def _empty_history(*_: Any, **__: Any) -> AsyncIterator[Any]:
            if False:
                yield None

        created_panel_msg = MagicMock(spec=discord.Message)
        created_panel_msg.pinned = False
        created_panel_msg.pin = AsyncMock()

        def _make_created_ch(cid: int, name: str) -> MagicMock:
            ch = MagicMock(spec=discord.TextChannel)
            ch.id = cid
            ch.name = name
            ch.mention = f"<#{cid}>"
            ch.guild = target_guild
            ch.category = new_cat
            ch.overwrites = {}
            ch.edit = AsyncMock()
            ch.history = MagicMock(
                side_effect=lambda *a, **kw: _empty_history(*a, **kw)
            )
            ch.send = AsyncMock(return_value=created_panel_msg)
            return ch

        new_verify_ch = _make_created_ch(7101, "✅・xác-minh")
        new_log_ch = _make_created_ch(7102, "nhật-ký-bảo-mật")
        new_rules_ch = _make_created_ch(7103, "rules")
        created_ch_map = {
            TEMP_ANCHOR_CHANNEL_NAME: anchor_ch,
            "✅・xác-minh": new_verify_ch,
            "nhật-ký-bảo-mật": new_log_ch,
            "rules": new_rules_ch,
        }
        created_ch_by_id = {7101: new_verify_ch, 7102: new_log_ch, 7103: new_rules_ch}

        sec_settings = Settings(
            "main-token",
            "m!",
            "",
            "test",
            Path(":memory:"),
            None,
            owner_id=777,
            security_bot_token="sec-token",
            security_client_id="500",
            security_client_secret="super-secret-value-for-testing-123456",
        )
        sec_bot = MoonysSecurityBot(sec_settings, self.bot.db, self.bot.locks)
        self.addAsyncCleanup(sec_bot.close)
        sec_verify = SecurityVerify(sec_bot)
        self.bot.security_bot = sec_bot

        now_int = int(now_ts())
        await self.bot.db.save_verified_member(
            VerifiedMemberToken(
                user_id=799,
                username="pulled_user",
                access_token=sec_bot.oauth._encrypt("tok-799"),
                refresh_token=sec_bot.oauth._encrypt("ref-799"),
                expires_at=now_int + 3600,
                verified_at=now_int - 50,
                source_guild_id=source_guild_id,
            )
        )

        join_payload_roles: list[list[int]] = []

        async def _fake_join(
            bot_token: str,
            guild_id: int,
            user_id: int,
            access_token: str,
            stop: Any,
            before_request: Any,
            *,
            role_ids: Any = None,
        ) -> bool:
            before_request()
            join_payload_roles.append(list(role_ids or ()))
            return True

        fake_oauth = MagicMock()
        fake_oauth.join = AsyncMock(side_effect=_fake_join)
        fake_oauth.tokens = AsyncMock(
            return_value=OAuthTokens("cb-access", "cb-refresh", 604800)
        )
        fake_oauth.identity = AsyncMock(return_value=(41, "user41"))
        sec_bot.oauth._client = fake_oauth

        orig_get_ch = target_guild.get_channel
        orig_get_role = target_guild.get_role
        fake_icon = SimpleNamespace(url="https://cdn.discordapp.com/icons/100/new.png")
        restore_ctx = _make_ctx(bot_owner)
        self.addCleanup(ALLOWED_GUILD_IDS.discard, target_guild.id)

        with (
            patch.object(
                self.bot,
                "get_guild",
                side_effect=lambda gid: (
                    target_guild if gid == target_guild.id else None
                ),
            ),
            patch.object(
                discord.Guild,
                "channels",
                property(lambda _: [old_target_cat, old_target_ch, anchor_ch]),
            ),
            patch.object(discord.Role, "delete", AsyncMock()) as role_del_mock,
            patch.object(discord.Role, "edit", AsyncMock()) as default_role_edit,
            patch.object(
                discord.Guild,
                "create_role",
                AsyncMock(return_value=new_member_role),
            ),
            patch.object(
                discord.Guild,
                "create_category",
                AsyncMock(return_value=new_cat),
            ),
            patch.object(
                discord.Guild,
                "create_text_channel",
                AsyncMock(side_effect=lambda name, **kw: created_ch_map[name]),
            ),
            patch.object(
                discord.Guild,
                "get_channel",
                side_effect=lambda cid: created_ch_by_id.get(cid, orig_get_ch(cid)),
            ),
            patch.object(
                discord.Guild,
                "get_role",
                side_effect=lambda rid: (
                    new_member_role if rid == 9101 else orig_get_role(rid)
                ),
            ),
            patch.object(discord.Guild, "icon", property(lambda _: fake_icon)),
            patch.object(sec_bot, "get_guild", return_value=target_guild),
            patch.object(sec_bot, "get_cog", return_value=sec_verify),
            patch.object(
                self.bot.tree, "sync", AsyncMock(return_value=[])
            ) as main_sync,
            patch.object(sec_bot.tree, "sync", AsyncMock(return_value=[])) as sec_sync,
            patch.object(self.bot, "fetch_user", AsyncMock(return_value=None)),
            patch.object(discord.Member, "edit", AsyncMock()) as aio_bot_nick_edit,
            patch("bot.services.migration.asyncio.sleep", AsyncMock()),
            patch("bot.cogs.utility.asyncio.sleep", AsyncMock()),
        ):
            await mig_cog.aio_restore.callback(
                mig_cog, restore_ctx, str(target_guild.id), None
            )

        # 4. Assert Whitelist, Wipe, Anchor cleanup, Rebuild, Verify activation, NO pull & Report!
        self.assertTrue(is_allowed_guild(target_guild.id))
        old_target_ch.delete.assert_awaited_once()
        old_target_cat.delete.assert_awaited_once()
        # Temporary anchor channel was NOT deleted during wipe, then cleaned up at the end!
        anchor_ch.delete.assert_awaited_once()
        self.assertGreaterEqual(role_del_mock.await_count, 3)
        default_role_edit.assert_awaited_once()
        main_sync.assert_awaited_once()
        sec_sync.assert_awaited_once()
        self.assertGreaterEqual(aio_bot_nick_edit.await_count, 1)
        self.assertTrue(
            all(
                call.kwargs.get("nick") == ".gg/moonys"
                for call in aio_bot_nick_edit.await_args_list
            )
        )

        target_cfg = await self.bot.db.config(target_guild.id)
        self.assertTrue(target_cfg.security_initialized)
        self.assertEqual(target_cfg.security_member_role_id, 9101)
        self.assertEqual(target_cfg.security_verify_channel_id, 7101)
        self.assertEqual(target_cfg.security_log_channel_id, 7102)
        self.assertEqual(target_cfg.security_exempt_channel_ids, [8101, 7103])
        self.assertEqual(target_cfg.logs, 7102)
        cloned_ar = await self.bot.db.autoresponder_rules(target_guild.id)
        self.assertEqual(len(cloned_ar), 1)
        self.assertEqual(cloned_ar[0].allowed_channel_ids, [7103])

        # Verify panel & overwrites
        new_verify_ch.edit.assert_awaited_once()
        applied_ow = new_verify_ch.edit.await_args.kwargs["overwrites"][
            target_guild.default_role
        ]
        self.assertTrue(applied_ow.view_channel)
        self.assertTrue(applied_ow.read_message_history)
        self.assertFalse(applied_ow.send_messages)
        self.assertFalse(applied_ow.add_reactions)
        self.assertFalse(applied_ow.create_public_threads)
        self.assertFalse(applied_ow.create_private_threads)
        new_verify_ch.send.assert_awaited_once()
        self.assertEqual(
            new_verify_ch.send.await_args.kwargs["embed"].thumbnail.url, fake_icon.url
        )
        self.assertEqual(
            new_verify_ch.send.await_args.kwargs["view"].children[0].custom_id,
            VERIFY_PANEL_CUSTOM_ID,
        )
        created_panel_msg.pin.assert_awaited_once()

        # /aio restore does NOT pull members automatically (pull is handled manually via /pull)
        fake_oauth.join.assert_not_awaited()
        self.assertEqual(join_payload_roles, [])

        # Final report posted in restored log channel (7102) AND sent via Owner DM
        new_log_ch.send.assert_awaited_once()
        final_report = new_log_ch.send.await_args.kwargs["embed"]
        self.assertIn(
            "✅ Kênh xác minh đã ghim & Role Member đã đồng bộ",
            final_report.description,
        )
        self.assertIn("Xóa dữ liệu cũ (Wipe)", final_report.description)
        self.assertGreaterEqual(bot_owner.send.await_count, 2)

        # 5. Long 429 (>30s) during rebuild aborts channel creation gracefully without hanging
        rate_limited = discord.RateLimited(86400.0)
        rl_frame = ServerFrameBackup(
            guild_id=0,
            id=1,
            source_guild_id=1,
            source_guild_name="RL",
            channels=[
                {
                    "old_id": 10,
                    "type": "text",
                    "name": "c1",
                    "position": 0,
                    "overwrites": [],
                },
                {
                    "old_id": 11,
                    "type": "text",
                    "name": "c2",
                    "position": 1,
                    "overwrites": [],
                },
            ],
        )
        with patch.object(
            discord.Guild, "create_text_channel", AsyncMock(side_effect=rate_limited)
        ) as rl_create:
            rl_summary = await rebuild_server_frame(target_guild, rl_frame, pacing=0.0)
            rl_create.assert_awaited_once()
            self.assertEqual(rl_summary.channels_created, 0)
            self.assertTrue(any("50 kênh/24h" in e for e in rl_summary.errors))

        # 6. Clicking '✅ Xác minh ngay' on target_guild & completing OAuth2 callback grants new role 9101!
        click_inter = MagicMock(spec=discord.Interaction)
        click_inter.client = sec_bot
        click_inter.guild = target_guild
        click_inter.channel_id = 7101
        click_inter.user = member_regular
        click_inter.response.is_done.return_value = False
        click_inter.response.send_message = AsyncMock()
        await sec_verify.verify(click_inter)
        oauth_btn_url = (
            click_inter.response.send_message.await_args.kwargs["view"].children[0].url
        )
        state_val = parse_qs(urlsplit(oauth_btn_url).query)["state"][0]
        self.assertTrue(state_val.startswith(f"{target_guild.id}:{member_regular.id}:"))
        consumed = sec_bot.oauth._consume_state(state_val)
        self.assertIsNotNone(consumed)
        self.assertEqual(consumed.guild_id, target_guild.id)

        with (
            patch.object(sec_bot, "is_ready", return_value=True),
            patch.object(sec_bot, "get_guild", return_value=target_guild),
            patch.object(
                discord.Guild,
                "get_role",
                side_effect=lambda rid: (
                    new_member_role if rid == 9101 else orig_get_role(rid)
                ),
            ),
            patch.object(
                discord.Guild, "fetch_member", AsyncMock(return_value=member_regular)
            ),
            patch.object(discord.Member, "add_roles", AsyncMock()) as grant_role_mock,
        ):
            verified_guild = await sec_bot.oauth._verify(consumed, "oauth-code-xyz")
            self.assertEqual(verified_guild.id, target_guild.id)
            grant_role_mock.assert_awaited_once()
            self.assertEqual(grant_role_mock.await_args.args[0].id, 9101)

    async def test_bot_nickname_enforcement_events_command_aio_and_help(self) -> None:
        from bot.cogs.help import Help, can_view_command, discover_commands
        from bot.cogs.utility import (
            DEFAULT_BOT_NICKNAME,
            Utility,
            enforce_bot_nicknames,
        )
        from bot.config import ALLOWED_GUILD_ID
        from bot.utils.discord_io import Problem, RankDenied

        utility = self.bot.cog(Utility)
        utility._boot_nick_delay = 0.0
        utility._join_nick_delay = 0.0
        utility._nick_pace = 0.0
        help_cog = self.bot.cog(Help)

        class _Role:
            def __init__(self, position: int) -> None:
                self.position = position

            def __lt__(self, other: object) -> bool:
                return isinstance(other, _Role) and self.position < other.position

        def _make_role(pos: int) -> _Role:
            return _Role(pos)

        def _make_member(
            uid: int,
            *,
            bot: bool,
            nick: str | None,
            top_role_pos: int,
            guild: Any,
            manage_nicknames: bool = False,
            edit_side_effect: Any = None,
        ) -> MagicMock:
            m = MagicMock(spec=discord.Member)
            m.id = uid
            m.bot = bot
            m.nick = nick
            m.name = f"user-{uid}"
            m.display_name = nick or m.name
            m.guild = guild
            m.top_role = _make_role(top_role_pos)
            m.guild_permissions = discord.Permissions(manage_nicknames=manage_nicknames)

            async def _edit(
                *, nick: str | None = None, reason: str | None = None
            ) -> None:
                if edit_side_effect is not None:
                    raise edit_side_effect
                m.nick = nick

            m.edit = AsyncMock(side_effect=_edit)
            return m

        guild = MagicMock(spec=discord.Guild)
        guild.id = ALLOWED_GUILD_ID
        guild.name = "Moonys Official"
        guild.owner_id = 10

        me_bot = _make_member(
            1,
            bot=True,
            nick=None,
            top_role_pos=50,
            guild=guild,
            manage_nicknames=True,
        )
        bot_lower = _make_member(
            201, bot=True, nick="MusicBot", top_role_pos=20, guild=guild
        )
        bot_already = _make_member(
            202, bot=True, nick=DEFAULT_BOT_NICKNAME, top_role_pos=15, guild=guild
        )
        bot_higher = _make_member(
            203, bot=True, nick="HigherBot", top_role_pos=80, guild=guild
        )
        bot_err = _make_member(
            204,
            bot=True,
            nick="ErrBot",
            top_role_pos=10,
            guild=guild,
            edit_side_effect=discord.Forbidden(
                SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions"
            ),
        )
        human = _make_member(
            301, bot=False, nick="MemberOne", top_role_pos=5, guild=guild
        )
        guild.me = me_bot
        guild.members = [me_bot, bot_lower, bot_already, bot_higher, bot_err, human]
        guild.get_member = lambda uid: next(
            (m for m in guild.members if m.id == uid), None
        )

        # 1. enforce_bot_nicknames renames self + lower bots, skips synced/higher/forbidden/humans
        updated, skipped = await enforce_bot_nicknames(
            guild, DEFAULT_BOT_NICKNAME, pace_seconds=0.0
        )
        self.assertEqual((updated, skipped), (2, 2))
        self.assertEqual(me_bot.nick, DEFAULT_BOT_NICKNAME)
        self.assertEqual(bot_lower.nick, DEFAULT_BOT_NICKNAME)
        bot_already.edit.assert_not_awaited()
        bot_higher.edit.assert_not_awaited()
        human.edit.assert_not_awaited()
        self.assertEqual(
            bot_lower.edit.await_args.kwargs["reason"],
            "Tự động đồng bộ biệt danh Bot (.gg/moonys)",
        )

        # 2. Without manage_nicknames, guild.me can still rename itself while other bots are skipped
        me_bot.nick = None
        me_bot.guild_permissions = discord.Permissions(manage_nicknames=False)
        bot_lower.nick = "ResetNick"
        bot_lower.edit.reset_mock()
        updated_no_perm, skipped_no_perm = await enforce_bot_nicknames(
            guild, DEFAULT_BOT_NICKNAME, pace_seconds=0.0
        )
        self.assertEqual((updated_no_perm, skipped_no_perm), (1, 3))
        self.assertEqual(me_bot.nick, DEFAULT_BOT_NICKNAME)
        bot_lower.edit.assert_not_awaited()
        me_bot.guild_permissions = discord.Permissions(manage_nicknames=True)

        # 3. on_ready runs once per boot across allowed guilds only
        other_guild = MagicMock(spec=discord.Guild)
        other_guild.id = 999999999
        other_me = _make_member(
            1,
            bot=True,
            nick=None,
            top_role_pos=50,
            guild=other_guild,
            manage_nicknames=True,
        )
        other_guild.me = other_me
        other_guild.members = [other_me]

        bot_lower.nick = "BootTarget"
        with patch.object(
            type(self.bot), "guilds", property(lambda _: [guild, other_guild])
        ):
            await utility.on_ready()
            self.assertIsNotNone(utility._boot_nick_task)
            await utility._boot_nick_task
            self.assertEqual(bot_lower.nick, DEFAULT_BOT_NICKNAME)
            other_me.edit.assert_not_awaited()

            # Second on_ready (reconnect) does NOT re-run boot sync
            bot_lower.nick = "AfterReconnect"
            first_task = utility._boot_nick_task
            await utility.on_ready()
            self.assertIs(utility._boot_nick_task, first_task)
            self.assertEqual(bot_lower.nick, "AfterReconnect")

        # 4. on_member_join automatically sets .gg/moonys for newly joined bots only
        joined_bot = _make_member(
            205, bot=True, nick=None, top_role_pos=12, guild=guild
        )
        guild.members.append(joined_bot)
        await utility.on_member_join(joined_bot)
        self.assertEqual(joined_bot.nick, DEFAULT_BOT_NICKNAME)
        self.assertEqual(
            joined_bot.edit.await_args.kwargs["reason"],
            "Tự động đặt biệt danh cho Bot mới",
        )
        await utility.on_member_join(human)
        human.edit.assert_not_awaited()

        # 5. on_member_update anti-tamper lock + 3s per-member cooldown guard
        before_bot = _make_member(
            206, bot=True, nick=DEFAULT_BOT_NICKNAME, top_role_pos=12, guild=guild
        )
        after_bot = _make_member(
            206, bot=True, nick="TamperedName", top_role_pos=12, guild=guild
        )
        await utility.on_member_update(before_bot, after_bot)
        after_bot.edit.assert_awaited_once_with(
            nick=DEFAULT_BOT_NICKNAME,
            reason="Khóa biệt danh Bot mặc định (.gg/moonys)",
        )
        # Immediate repeat within 3s is blocked by cooldown guard (no edit loop)
        after_bot.nick = "SecondTamper"
        await utility.on_member_update(before_bot, after_bot)
        after_bot.edit.assert_awaited_once()
        # Same nick update or human update ignored
        same_after = _make_member(
            207, bot=True, nick="Unchanged", top_role_pos=12, guild=guild
        )
        await utility.on_member_update(same_after, same_after)
        same_after.edit.assert_not_awaited()

        # 6. /botnick command (@is_guild_owner() + aliases + EmbedFactory summary + validation)
        owner_member = _make_member(
            guild.owner_id, bot=False, nick=None, top_role_pos=99, guild=guild
        )
        regular_member = _make_member(
            404, bot=False, nick=None, top_role_pos=1, guild=guild
        )

        def _ctx_for(author: Any) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = author
            ctx.interaction = None
            ctx.send = AsyncMock()
            return ctx

        with self.assertRaises(RankDenied):
            await utility.botnick.callback(utility, _ctx_for(regular_member))

        with self.assertRaises(Problem):
            await utility.botnick.callback(
                utility, _ctx_for(owner_member), nickname="x" * 33
            )

        bot_lower.nick = "ManualSyncBot"
        owner_ctx = _ctx_for(owner_member)
        await utility.botnick.callback(utility, owner_ctx)
        self.assertEqual(bot_lower.nick, DEFAULT_BOT_NICKNAME)
        summary_embed = owner_ctx.send.await_args.kwargs["embed"]
        self.assertIn("✅ Đã đổi tên: **1** bot", summary_embed.description)
        self.assertIn("⚠️ Bỏ qua do role cao hơn: **2** bot", summary_embed.description)

        # Prefix aliases & compact prefix discovery + /help [Owner Server] visibility
        cmd = self.bot.get_command("botnick")
        self.assertIsNotNone(cmd)
        self.assertEqual(tuple(cmd.aliases), ("syncbotnick", "botname"))
        self.assertIs(self.bot.get_command("syncbotnick"), cmd)
        self.assertIs(self.bot.get_command("botname"), cmd)

        discovered = discover_commands(self.bot)
        self.assertIn("botnick", discovered)
        info = discovered["botnick"]
        self.assertTrue(info.has_slash)
        self.assertTrue(info.has_prefix)
        self.assertEqual(info.rank, "OWNER_SERVER")
        self.assertEqual(info.badge, "[Owner Server]")
        self.assertFalse(await can_view_command(self.bot, info, regular_member))
        self.assertTrue(await can_view_command(self.bot, info, owner_member))
        reg_help = await help_cog._visible_commands(regular_member)
        own_help = await help_cog._visible_commands(owner_member)
        self.assertNotIn("botnick", reg_help)
        self.assertIn("botnick", own_help)

    async def test_copy_roles_non_destructive_excludes_bot_roles_and_preserves_hierarchy(
        self,
    ) -> None:
        from bot.cogs.help import can_view_command, discover_commands
        from bot.cogs.migration import Migration
        from bot.utils.discord_io import Problem, RankDenied
        from bot.utils.embed_factory import Tone
        from bot.utils.security_helpers import DEFAULT_BOT_OWNER_ID

        mig_cog = self.bot.cog(Migration)

        def _make_role(
            rid: int,
            name: str,
            pos: int,
            *,
            is_default: bool = False,
            managed: bool = False,
            tags: Any = None,
            color_val: int = 0x5865F2,
            hoist: bool = False,
            mentionable: bool = False,
            perms: int = 0,
        ) -> MagicMock:
            r = MagicMock(spec=discord.Role)
            r.id = rid
            r.name = name
            r.position = pos
            r.managed = managed
            r.tags = tags
            r.color = discord.Color(color_val)
            r.hoist = hoist
            r.mentionable = mentionable
            r.permissions = discord.Permissions(perms)
            r.is_default.return_value = is_default
            r.delete = AsyncMock()
            r.edit = AsyncMock()
            return r

        source_guild = MagicMock(spec=discord.Guild)
        source_guild.id = 555001
        source_guild.name = "Source Moonys"
        source_guild.roles = [
            _make_role(555001, "@everyone", 0, is_default=True),
            _make_role(
                10,
                "Member",
                1,
                color_val=0x112233,
                hoist=True,
                mentionable=False,
                perms=1024,
            ),
            _make_role(
                11,
                "VIP",
                2,
                color_val=0xFFD700,
                hoist=True,
                mentionable=True,
                perms=2048,
            ),
            _make_role(12, "  existing role  ", 3),
            _make_role(13, "Moonys BOT", 4, managed=True),
            _make_role(
                14,
                "Server Booster",
                5,
                tags=SimpleNamespace(premium_subscriber=True, bot_id=None),
            ),
            _make_role(
                15,
                "MusicBotRole",
                6,
                tags=SimpleNamespace(bot_id=999, integration_id=None),
            ),
            _make_role(
                16,
                "Mod",
                7,
                color_val=0xFF4455,
                hoist=True,
                mentionable=True,
                perms=8192,
            ),
        ]

        target_guild = MagicMock(spec=discord.Guild)
        target_guild.id = 666002
        target_guild.name = "Target Moonys"
        target_guild.owner_id = 888
        existing_role = _make_role(901, "Existing Role", 1)
        bot_top_role = _make_role(999, "Moonys Top", 10, managed=True)
        target_guild.roles = [
            _make_role(666002, "@everyone", 0, is_default=True),
            existing_role,
            bot_top_role,
        ]
        target_me = MagicMock(spec=discord.Member)
        target_me.id = 1
        target_me.top_role = bot_top_role
        target_me.guild_permissions = discord.Permissions(manage_roles=True)
        target_guild.me = target_me
        existing_ch = MagicMock(spec=discord.TextChannel)
        existing_ch.delete = AsyncMock()
        target_guild.channels = [existing_ch]

        created_order: list[str] = []
        created_objs: list[MagicMock] = []
        rate_limit_once = [True]

        async def _fake_create_role(**kwargs: Any) -> MagicMock:
            if rate_limit_once[0]:
                rate_limit_once[0] = False
                raise discord.RateLimited(0.1)
            created_order.append(kwargs["name"])
            obj = _make_role(
                2000 + len(created_objs),
                kwargs["name"],
                1,
                color_val=kwargs["color"].value,
                hoist=kwargs["hoist"],
                mentionable=kwargs["mentionable"],
                perms=kwargs["permissions"].value,
            )
            created_objs.append(obj)
            return obj

        target_guild.create_role = AsyncMock(side_effect=_fake_create_role)
        target_guild.edit_role_positions = AsyncMock()

        regular_member = MagicMock(spec=discord.Member)
        regular_member.id = 401
        regular_member.guild = target_guild
        guild_owner = MagicMock(spec=discord.Member)
        guild_owner.id = target_guild.owner_id
        guild_owner.guild = target_guild
        bot_owner = MagicMock(spec=discord.Member)
        bot_owner.id = DEFAULT_BOT_OWNER_ID
        bot_owner.guild = target_guild

        def _make_ctx(author: Any) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = target_guild
            ctx.author = author
            ctx.interaction = None
            ctx.send = AsyncMock()
            return ctx

        # 1. Strictly Owner BOT only (regular members and Server Owner denied)
        for denied in (regular_member, guild_owner):
            with self.assertRaises(RankDenied) as err:
                await mig_cog.copy_roles.callback(
                    mig_cog, _make_ctx(denied), str(source_guild.id), None
                )
            self.assertEqual(err.exception.rank, "Owner BOT")

        # 2. Same source & target rejected
        with (
            patch.object(self.bot, "get_guild", return_value=target_guild),
            self.assertRaises(Problem),
        ):
            await mig_cog.copy_roles.callback(
                mig_cog, _make_ctx(bot_owner), str(target_guild.id), None
            )

        # 3. Non-destructive copy: zero deletions, skips 3 bot/system roles & 1 existing role,
        #    creates 3 missing custom roles bottom-to-top with Retry-After handling, reorders below top_role
        ok_ctx = _make_ctx(bot_owner)
        with (
            patch.object(
                self.bot,
                "get_guild",
                side_effect=lambda gid: (
                    source_guild
                    if gid == source_guild.id
                    else (target_guild if gid == target_guild.id else None)
                ),
            ),
            patch("bot.services.migration.asyncio.sleep", AsyncMock()),
        ):
            await mig_cog.copy_roles.callback(
                mig_cog, ok_ctx, str(source_guild.id), None
            )

        existing_role.delete.assert_not_awaited()
        existing_role.edit.assert_not_awaited()
        existing_ch.delete.assert_not_awaited()
        self.assertEqual(created_order, ["Member", "VIP", "Mod"])
        self.assertEqual(
            target_guild.create_role.await_args.kwargs["reason"],
            f"Copy roles từ {source_guild.id}",
        )
        target_guild.edit_role_positions.assert_awaited_once()
        pos_map = target_guild.edit_role_positions.await_args.kwargs["positions"]
        self.assertEqual(
            [pos_map[r] for r in created_objs],
            [1, 2, 3],
        )
        self.assertTrue(all(pos < bot_top_role.position for pos in pos_map.values()))

        embed = ok_ctx.send.await_args.kwargs["embed"]
        self.assertEqual(embed.color.value, Tone.BRAND.value)
        self.assertIn("✅ Đã tạo mới: **3** role", embed.description)
        self.assertIn("⏭️ Bỏ qua do đã tồn tại: **1** role", embed.description)
        self.assertIn("🤖 Bỏ qua role Bot/Hệ thống: **3** role", embed.description)

        # 4. Registered in /help under [Owner BOT]
        discovered = discover_commands(self.bot)
        self.assertIn("copy-roles", discovered)
        info = discovered["copy-roles"]
        self.assertEqual(info.rank, "OWNER_BOT")
        self.assertEqual(info.badge, "[Owner BOT]")
        self.assertFalse(await can_view_command(self.bot, info, guild_owner))
        self.assertTrue(await can_view_command(self.bot, info, bot_owner))
