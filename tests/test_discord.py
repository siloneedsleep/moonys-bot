from __future__ import annotations

import unittest
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, call, patch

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
from bot.ui.v2_factory import extract_v2_text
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
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])) as sync:
            await self.bot.setup_hook()
            self.assertEqual(
                sync.await_args_list,
                [call(guild=discord.Object(id=DEFAULT_TARGET_GUILD_ID)), call()],
            )
        # The fixture uses a small synthetic guild ID for the existing feature tests.
        allow_test_guild = patch(
            "bot.cogs.antiscam.is_allowed_guild", return_value=True
        )
        allow_test_guild.start()
        self.addCleanup(allow_test_guild.stop)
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
        self.assertEqual(len(self.bot.cogs), 49)
        self.assertLessEqual(len(self.bot.tree.get_commands()), 100)
        self.assertIsNone(self.bot.help_command)
        self.assertIn("bot.cogs.autoquest", self.bot.extensions)
        self.assertIn("bot.cogs.gacha", self.bot.extensions)
        self.assertIn("bot.cogs.troll", self.bot.extensions)
        self.assertIn("bot.cogs.tet_events", self.bot.extensions)
        self.assertIn("bot.cogs.tet_kitchen", self.bot.extensions)
        self.assertIn("bot.cogs.loan", self.bot.extensions)
        self.assertIn("bot.cogs.web_sync", self.bot.extensions)
        self.assertIn("bot.cogs.miniapp", self.bot.extensions)
        self.assertIn("bot.cogs.tet", self.bot.extensions)
        self.assertIn("bot.cogs.quests", self.bot.extensions)
        self.assertIn("bot.cogs.bug_report", self.bot.extensions)
        self.assertIn("bot.cogs.winter", self.bot.extensions)
        self.assertIn("bot.cogs.voice_ai", self.bot.extensions)
        self.assertIn("bot.cogs.ticket", self.bot.extensions)
        self.assertIn("bot.cogs.leveling", self.bot.extensions)
        self.assertIn("bot.cogs.audit_logs", self.bot.extensions)
        self.assertIn("bot.cogs.verify_start", self.bot.extensions)
        self.assertIn("bot.cogs.help", self.bot.extensions)
        self.assertIn("bot.cogs.admin", self.bot.extensions)
        self.assertIn("bot.cogs.owner", self.bot.extensions)
        self.assertIn("bot.cogs.utility", self.bot.extensions)
        self.assertIn("bot.cogs.birthday", self.bot.extensions)
        self.assertIn("bot.cogs.emoji_stealer", self.bot.extensions)
        self.assertIn("bot.cogs.greeter", self.bot.extensions)
        self.assertIn("bot.cogs.security", self.bot.extensions)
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
            "event-manager",
        ):
            self.assertIsNotNone(self.bot.tree.get_command(slash_only))
            self.assertIsNone(self.bot.get_command(slash_only))
        em_group = self.bot.tree.get_command("event-manager")
        for sub_name in ("add", "remove", "list"):
            self.assertIsNotNone(em_group.get_command(sub_name))
        self.assertIsNone(self.bot.tree.get_command("presence-panel"))
        self.assertIsNone(self.bot.tree.get_command("lang"))
        self.assertIs(self.bot.get_command("lang"), self.bot.get_command("language"))
        for removed in (
            "aio",
            "backup",
            "restore",
            "copy_role",
            "copy-roles",
            "pull",
            "migrate-notice",
            "security-stats",
            "security-blacklist",
        ):
            self.assertIsNone(self.bot.tree.get_command(removed))
        for name in (
            "start",
            "security-whitelist",
            "antiraid",
            "panic",
            "unpanic",
            "quarantine",
            "unquarantine",
            "addrole",
            "addauto",
            "afk",
            "autokey",
            "autores",
            "ban",
            "birthday",
            "baucua",
            "buyauto",
            "lixi",
            "gieoque",
            "tettop",
            "tetconfig",
            "gacha",
            "inventory",
            "use",
            "gachaconfig",
            "gconfig",
            "gcreate",
            "gend",
            "greroll",
            "glist",
            "help",
            "kick",
            "language",
            "purge",
            "removeauto",
            "say",
            "serverinfo",
            "setbal",
            "steal",
            "steal-sticker",
            "teleport",
            "tpall",
            "welcome",
            "voan",
        ):
            self.assertIsNotNone(self.bot.get_command(name))
            self.assertIsNotNone(self.bot.tree.get_command(name))
        for prefix_only in (
            "birthday-config",
            "birthday-list",
            "birthday-remove",
            "birthday-set",
            "roiroom",
            "sync",
            "treoroom",
            "botnick",
            "geminikeys",
            "boosters",
            "warnings",
            "clearwarns",
            "mute",
            "unban",
            "unmute",
            "warn",
        ):
            self.assertIsNotNone(self.bot.get_command(prefix_only))
            self.assertIsNone(self.bot.tree.get_command(prefix_only))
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
            slash = self.bot.tree.get_command("fun").get_command("leaderboard") if name == "leaderboard" else self.bot.tree.get_command(name)
            self.assertEqual(slash.extras["category"], category)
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

    async def test_leveling_restrictions_use_v2(self) -> None:
        guild, channel = self.guild, self.guild.get_channel(201)
        member = MagicMock(spec=discord.Member, id=44221)
        member.guild = guild
        member.guild_permissions = discord.Permissions.none()
        ctx = MagicMock(spec=commands.Context)
        ctx.guild, ctx.author, ctx.bot, ctx.channel = guild, member, self.bot, channel
        ctx.command, ctx.message, ctx.send = self.bot.get_command("rank"), AsyncMock(), AsyncMock()
        await self.bot.db.configure(guild.id, mode="WHITELIST", channels=[])
        for slash in (False, True):
            ctx.interaction = MagicMock() if slash else None
            with self.assertRaises(Handled):
                await command_guard(ctx)
            kwargs = ctx.send.await_args.kwargs
            self.assertIsInstance(kwargs["view"], discord.ui.LayoutView)
            self.assertNotIn("embed", kwargs)
            if slash:
                self.assertTrue(kwargs["ephemeral"])
            else:
                self.assertEqual(kwargs["delete_after"], 5)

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
            msg.id = 124
            msg.message_snapshots = [block("@here gift")]
            await cog.on_message(msg)
            self.assertEqual(timeout.await_count, 2)
            ban.assert_not_awaited()
            self.assertEqual(msg.delete.await_count, 2)
            appeal = await self.bot.db.find(Appeal, guild.id, msg.author.id)
            self.assertEqual(appeal.incident, msg.id)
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
        discord.Role.edit.assert_not_awaited()
        self.assertEqual(
            discord.Guild.edit.await_args.kwargs["verification_level"],
            discord.VerificationLevel.low,
        )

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

        # Cross-channel spam (>= 3 channels in 15s) with link -> deletes all 3 and quarantines the sender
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
        with patch.object(quarantine, "open_case", AsyncMock()) as open_case:
            for m in msgs:
                await cog.on_message(m)
            open_case.assert_awaited_once()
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
        await help_cog.help_command.callback(help_cog, reg_ctx, command_name=None)
        reg_kwargs = reg_ctx.send.await_args.kwargs
        self.assertNotIn("embed", reg_kwargs)
        self.assertNotIn("content", reg_kwargs)
        reg_view = reg_kwargs["view"]
        self.assertIsInstance(reg_view, HelpView)
        self.assertIsInstance(reg_view, discord.ui.LayoutView)
        self.assertEqual(reg_view.timeout, 60.0)
        self.assertIn("`!`", extract_v2_text(reg_view))
        select = reg_view.select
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
                "games",
                "zoo",
                "social",
                "marriage",
                "winter",
                "tet",
                "utility",
            ],
        )
        self.assertNotIn("admin", option_keys)

        # Switching category via Select updates V2 Container with both slash & prefix syntax
        inter = MagicMock(spec=discord.Interaction)
        inter.user = regular
        inter.message = reg_view.message
        inter.response.edit_message = AsyncMock()
        select._values = ["economy"]
        await select.callback(inter)
        econ_kwargs = inter.response.edit_message.await_args.kwargs
        self.assertNotIn("embed", econ_kwargs)
        econ_text = extract_v2_text(econ_kwargs["view"])
        self.assertIn("`/daily`", econ_text)
        self.assertIn("`!daily`", econ_text)
        self.assertNotIn("/gend", econ_text)
        self.assertNotIn("/greroll", econ_text)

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
        await help_cog.help_command.callback(help_cog, admin_ctx, command_name=None)
        admin_view = admin_ctx.send.await_args.kwargs["view"]
        admin_select = admin_view.select
        self.assertIn("admin", [opt.value for opt in admin_select.options])
        admin_inter = MagicMock(spec=discord.Interaction)
        admin_inter.user = admin
        admin_inter.message = admin_view.message
        admin_inter.response.edit_message = AsyncMock()
        admin_select._values = ["admin"]
        await admin_select.callback(admin_inter)
        admin_text = extract_v2_text(admin_inter.response.edit_message.await_args.kwargs["view"])
        self.assertIn("`/setup`", admin_text)
        self.assertIn("`[Owner Server]`", admin_text)
        self.assertIn("`/say`", admin_text)

        # 3. Single-command lookup: blocked for non-admin on admin commands & unknown commands
        for hidden_cmd in ("setup", "panic", "gend", "greroll", "nonexistent"):
            blocked_ctx = make_ctx(regular)
            await help_cog.help_command.callback(help_cog, blocked_ctx, command_name=hidden_cmd)
            warn_embed = blocked_ctx.send.await_args.kwargs["embed"]
            self.assertEqual(warn_embed.color.value, 0xD89A32)  # Tone.WARN

        # Allowed single-command lookup displays syntax, params, cooldown, restriction, perms
        await self.bot.db.configure(
            guild.id, mode="WHITELIST", channels=[], language="en"
        )
        daily_ctx = make_ctx(regular)
        await help_cog.help_command.callback(help_cog, daily_ctx, command_name="!daily")
        daily_view = daily_ctx.send.await_args.kwargs["view"]
        self.assertIsInstance(daily_view, discord.ui.LayoutView)
        daily_text = extract_v2_text(daily_view)
        self.assertIn("`/daily`", daily_text)
        self.assertIn("`!daily`", daily_text)
        self.assertIn("Once per Vietnam calendar day", daily_text)
        self.assertIn("WHITELIST", daily_text)
        self.assertIn("Blocked in this channel", daily_text)

        # Owner lookup of /gcreate displays parameters & Event Manager permissions
        gcreate_ctx = make_ctx(admin)
        await help_cog.help_command.callback(help_cog, gcreate_ctx, command_name="/gcreate")
        gcreate_text = extract_v2_text(gcreate_ctx.send.await_args.kwargs["view"])
        self.assertIn("`prize`", gcreate_text)
        self.assertIn("`auto_coin_payout`", gcreate_text)
        self.assertIn("Event Manager", gcreate_text)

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

        # Tier 1 / Tier 2 parity inside a guild: Owner BOT & Guild Owner have identical owner privileges
        self.assertTrue(await check_bot_owner(self.bot, bot_owner))
        self.assertTrue(await check_bot_owner(self.bot, guild_owner))
        self.assertFalse(await check_bot_owner(self.bot, non_owner_admin))
        self.assertFalse(await check_bot_owner(self.bot, regular))
        with patch.object(self.bot, "is_owner", AsyncMock(return_value=True)):
            self.assertTrue(await check_bot_owner(self.bot, regular))

        # Both guild owner & Owner BOT pass; non-owner admin & regular fail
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

        # Reserve a test slot when the real global command tree is at Discord's limit.
        self.bot.tree.remove_command("ask")
        await self.bot.add_cog(OwnerTestCog())
        try:
            botsecret = self.bot.get_command("botsecret")
            serveronly = self.bot.get_command("serveronly")

            # Prefix check denial raises RankDenied on non-owner admin & regular; allows Guild Owner & Owner BOT
            ctx_go = MagicMock(spec=commands.Context)
            ctx_go.bot, ctx_go.guild, ctx_go.author = self.bot, guild, guild_owner
            ctx_go.interaction = None
            ctx_go.command = None
            self.assertTrue(await botsecret.can_run(ctx_go))

            ctx_adm_bot = MagicMock(spec=commands.Context)
            ctx_adm_bot.bot, ctx_adm_bot.guild, ctx_adm_bot.author = (
                self.bot,
                guild,
                non_owner_admin,
            )
            ctx_adm_bot.interaction = None
            ctx_adm_bot.command = None
            with self.assertRaises(RankDenied) as bot_exc:
                await botsecret.can_run(ctx_adm_bot)
            self.assertEqual(bot_exc.exception.rank, "Owner BOT")

            # failure() renders Danger Embed naming the required rank
            ctx_adm_bot.send = AsyncMock()
            await failure(ctx_adm_bot, bot_exc.exception)
            denied_embed = ctx_adm_bot.send.await_args.kwargs["embed"]
            self.assertEqual(denied_embed.color.value, 0xD64550)  # Tone.DANGER
            self.assertIn("Owner BOT", denied_embed.title)
            self.assertIn("Owner BOT", denied_embed.description)

            # Slash check on HybridCommand app_command denies non-owner admin, allows Guild Owner & Owner BOT
            inter_adm = MagicMock(spec=discord.Interaction)
            inter_adm.client, inter_adm.guild, inter_adm.user = (
                self.bot,
                guild,
                non_owner_admin,
            )
            with self.assertRaises(RankDenied):
                await botsecret.app_command.checks[0](inter_adm)

            inter_go = MagicMock(spec=discord.Interaction)
            inter_go.client, inter_go.guild, inter_go.user = (
                self.bot,
                guild,
                guild_owner,
            )
            self.assertTrue(await botsecret.app_command.checks[0](inter_go))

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

            # Help visibility parity: Server Owner and Bot Owner see the exact same command set
            help_cog = self.bot.get_cog("Help")
            vis_admin = await help_cog._visible_commands(non_owner_admin)
            self.assertNotIn("botsecret", vis_admin)
            self.assertNotIn("setup", vis_admin)
            self.assertNotIn("say", vis_admin)
            self.assertNotIn("panic", vis_admin)
            self.assertNotIn("gend", vis_admin)
            self.assertIn("quarantine", vis_admin)

            vis_owner = await help_cog._visible_commands(guild_owner)
            self.assertIn("botsecret", vis_owner)
            self.assertIn("setup", vis_owner)
            self.assertIn("say", vis_owner)
            self.assertEqual(vis_owner["botsecret"].badge, "[Owner BOT]")
            self.assertEqual(vis_owner["setup"].badge, "[Owner Server]")
            self.assertEqual(vis_owner["say"].badge, "[Owner Server]")
            self.assertEqual(vis_owner["gend"].badge, "[Event Manager]")

            vis_bot_owner = await help_cog._visible_commands(bot_owner)
            self.assertEqual(set(vis_owner), set(vis_bot_owner))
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
            self.assertNotIn("embed", reply_kwargs)
            self.assertNotIn("content", reply_kwargs)
            say_v2 = reply_kwargs["view"]
            self.assertIsInstance(say_v2, discord.ui.LayoutView)
            say_v2_text = extract_v2_text(say_v2)
            self.assertIn("Thông báo", say_v2_text)
            self.assertIn("Thông báo bảo trì", say_v2_text)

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

        # Owner BOT toggles back to Vietnamese via /language (no arg -> toggle)
        owner_toggle_ctx = make_ctx(bot_owner)
        await admin_cog.language.callback(admin_cog, owner_toggle_ctx, None)
        self.assertEqual((await self.bot.db.config(guild.id)).language, "vi")
        vi_embed = owner_toggle_ctx.send.await_args.kwargs["embed"]
        self.assertEqual(vi_embed.title, "Đã cập nhật ngôn ngữ server")

        # 2. Interactive HelpView language button: locked to Owner Server / Owner BOT
        help_ctx = make_ctx(guild_owner)
        await help_cog.help_command.callback(help_cog, help_ctx, command_name=None)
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

        # Owner Server clicking HelpLanguageButton toggles DB & refreshes V2 View live
        good_inter = MagicMock(spec=discord.Interaction)
        good_inter.client = self.bot
        good_inter.guild = guild
        good_inter.user = guild_owner
        good_inter.message = help_view.message
        good_inter.response.edit_message = AsyncMock()
        await lang_btn.callback(good_inter)
        self.assertEqual((await self.bot.db.config(guild.id)).language, "en")
        self.assertEqual(lang_btn.label, "🌐 Language: English / Tiếng Việt")
        edit_kwargs = good_inter.response.edit_message.await_args.kwargs
        self.assertNotIn("embed", edit_kwargs)
        switched_view = edit_kwargs["view"]
        self.assertIn("Moonys BOT • Help Center", extract_v2_text(switched_view))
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
        member_regular = guild.get_member(41)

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

        # 3. Non-owner regular member is rejected on /presence; Guild Owner & Owner BOT both allowed
        with self.assertRaises(RankDenied) as exc_info:
            await owner_cog.presence.callback(owner_cog, make_inter(member_regular))
        self.assertEqual(exc_info.exception.rank, "Owner BOT")

        go_open = make_inter(guild_owner)
        with patch.object(self.bot, "change_presence", AsyncMock()):
            await owner_cog.presence.callback(owner_cog, go_open)
            self.assertIsInstance(
                go_open.edit_original_response.await_args.kwargs["view"],
                PresenceControlView,
            )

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

            # Stranger clicking Status dropdown is rejected (regular -> RankDenied; non-opener owner -> Problem)
            with self.assertRaises(RankDenied):
                await panel.status_select.callback(make_inter(member_regular))
            with self.assertRaises(Problem):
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

        # 5. /help displays [Owner BOT] badge for BOTH Guild Owner & Owner BOT
        vis_guild_owner = await help_cog._visible_commands(guild_owner)
        self.assertIn("presence", vis_guild_owner)
        self.assertEqual(vis_guild_owner["presence"].badge, "[Owner BOT]")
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
            self.assertNotIn("embed", kwargs)
            self.assertNotIn("content", kwargs)
            rules_card = kwargs["view"]
            self.assertIsInstance(rules_card, discord.ui.LayoutView)
            self.assertTrue(rules_card.is_persistent())
            rules_text = extract_v2_text(rules_card)
            self.assertIn(f"HỆ THỐNG QUẢN TRỊ {guild.name.upper()}", rules_text)
            self.assertIn("📜 NỘI QUY CỘNG ĐỒNG MOONYS", rules_text)
            self.assertIn("https://discord.com/terms", rules_text)
            self.assertIn("https://discord.com/guidelines", rules_text)
            self.assertIn("**5.", rules_text)
            self.assertIn("> ", rules_text)
            self.assertIn(
                f"{guild.name} • Tuân thủ nội quy để giữ môi trường văn minh",
                rules_text,
            )
            thumb_item = next(
                c for c in rules_card.walk_children() if isinstance(c, discord.ui.Thumbnail)
            )
            self.assertEqual(
                thumb_item.media.url, "https://cdn.example.com/server-icon.png"
            )
            gallery_item = next(
                c for c in rules_card.walk_children() if isinstance(c, discord.ui.MediaGallery)
            )
            self.assertEqual(
                gallery_item.items[0].media.url,
                "https://cdn.example.com/rules-banner.png",
            )
            agree_btn = next(
                c for c in rules_card.walk_children() if isinstance(c, RulesAgreeButton)
            )
            self.assertEqual(agree_btn.item.custom_id, f"rules:agree:{verify_role.id}")
            self.assertTrue(
                owner_inter.followup.send.await_args.kwargs["ephemeral"]
                if owner_inter.followup.send.await_count
                else owner_inter.response.send_message.await_args.kwargs["ephemeral"]
            )

            # /say with use_embed=True sets guild.icon.url as V2 Section Thumbnail automatically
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
            say_kwargs = send_mock.await_args.kwargs
            self.assertNotIn("embed", say_kwargs)
            self.assertNotIn("content", say_kwargs)
            say_thumb = next(
                c
                for c in say_kwargs["view"].walk_children()
                if isinstance(c, discord.ui.Thumbnail)
            )
            self.assertEqual(
                say_thumb.media.url, "https://cdn.example.com/server-icon.png"
            )

        # Fallback thumbnail to bot avatar when server has no icon & no RulesAgreeButton when omitted
        with (
            patch.object(Moonys, "user", property(lambda _: fake_bot_user)),
            patch.object(discord.Guild, "icon", property(lambda _: None)),
            patch.object(
                discord.TextChannel, "send", AsyncMock(return_value=posted_msg)
            ) as send_fallback,
        ):
            await admin_cog.rules.callback(admin_cog, _make_inter(guild_owner))
            fb_view = send_fallback.await_args.kwargs["view"]
            fb_thumb = next(
                c for c in fb_view.walk_children() if isinstance(c, discord.ui.Thumbnail)
            )
            self.assertEqual(fb_thumb.media.url, "https://cdn.example.com/bot.png")
            self.assertFalse(
                any(isinstance(c, RulesAgreeButton) for c in fb_view.walk_children())
            )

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

        # 1. Default target guild is 1363104385135153192 and commands live globally (no guild duplicates)
        self.assertEqual(DEFAULT_TARGET_GUILD_ID, 1363104385135153192)
        self.assertEqual(self.bot.settings.target_guild_id, 1363104385135153192)
        slash_count = len(self.bot.tree.get_commands())
        self.assertLessEqual(slash_count, 100)
        self.assertGreater(slash_count, 80)
        self.assertEqual(
            len(
                self.bot.tree.get_commands(
                    guild=discord.Object(id=DEFAULT_TARGET_GUILD_ID)
                )
            ),
            0,
        )

        # 2. Global sync clears leftover guild-scoped commands first, then syncs globally.
        fake_synced = [
            SimpleNamespace(name=c.name) for c in self.bot.tree.get_commands()
        ]
        dev_guild_id = 555555
        self.bot.settings = Settings(
            "offline",
            "!",
            "",
            "test",
            Path(":memory:"),
            dev_guild=dev_guild_id,
            owner_id=777,
        )
        self.bot.tree.copy_global_to(guild=discord.Object(id=DEFAULT_TARGET_GUILD_ID))
        self.bot.tree.copy_global_to(guild=discord.Object(id=dev_guild_id))
        with (
            patch.object(Moonys, "application_id", property(lambda _: 999888777)),
            patch.object(
                self.bot.tree, "sync", AsyncMock(return_value=fake_synced)
            ) as mock_sync,
            patch.object(
                self.bot.http, "bulk_upsert_global_commands", AsyncMock(return_value=[])
            ) as mock_clear_global,
        ):
            cleared_guilds, synced = await self.bot.sync_commands()
            self.assertEqual(cleared_guilds, [1363104385135153192, dev_guild_id])
            self.assertEqual(len(synced), slash_count)
            self.assertEqual(
                mock_sync.await_args_list,
                [
                    call(guild=discord.Object(id=1363104385135153192)),
                    call(guild=discord.Object(id=dev_guild_id)),
                    call(),
                ],
            )
            mock_clear_global.assert_not_awaited()
            self.assertEqual(
                len(
                    self.bot.tree.get_commands(
                        guild=discord.Object(id=DEFAULT_TARGET_GUILD_ID)
                    )
                ),
                0,
            )
            self.assertEqual(
                len(self.bot.tree.get_commands(guild=discord.Object(id=dev_guild_id))),
                0,
            )
            # In-memory global command tree MUST NOT be wiped
            self.assertEqual(len(self.bot.tree.get_commands()), slash_count)

        # Resilience: guild clear failure does not prevent global sync
        self.bot.settings = Settings(
            "offline", "!", "", "test", Path(":memory:"), None, owner_id=777
        )
        with patch.object(
            self.bot.tree,
            "sync",
            AsyncMock(
                side_effect=[
                    discord.HTTPException(
                        SimpleNamespace(status=403, reason="Missing Access"),  # type: ignore[arg-type]
                        "no access",
                    ),
                    fake_synced,
                ]
            ),
        ) as mock_resilient_sync:
            cleared_guilds, synced = await self.bot.sync_commands()
            self.assertEqual(cleared_guilds, [])
            self.assertEqual(len(synced), slash_count)
            self.assertEqual(
                mock_resilient_sync.await_args_list,
                [call(guild=discord.Object(id=1363104385135153192)), call()],
            )

        # 3. /sync & !sync reject regular members & non-owner admins; allow Guild Owner & Owner BOT (check/guild/global)
        non_owner_admin = MagicMock(spec=discord.Member)
        non_owner_admin.id = 88
        non_owner_admin.guild = guild
        non_owner_admin.guild_permissions = discord.Permissions(administrator=True)

        def _make_ctx(author: discord.Member) -> MagicMock:
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = guild
            ctx.author = author
            ctx.interaction = None
            ctx.send = AsyncMock()
            return ctx

        for denied in (member_regular, non_owner_admin):
            with self.assertRaises(RankDenied) as err:
                await owner_cog.sync.callback(owner_cog, _make_ctx(denied))
            self.assertEqual(err.exception.rank, "Owner BOT")

        # Server Owner can run msync check & msync global cleanly
        chk_ctx = _make_ctx(guild_owner)
        await owner_cog.sync.callback(owner_cog, chk_ctx, "check")
        self.assertIn(
            f"{slash_count}/100", chk_ctx.send.await_args.kwargs["embed"].description
        )

        # 4. Owner BOT & Guild Owner sync globally and receive a Vietnamese embed.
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
            self.assertEqual(
                mock_sync.await_args_list,
                [call(guild=discord.Object(id=1363104385135153192)), call()],
            )
            mock_clear_global.assert_not_awaited()
            embed = ok_ctx.send.await_args.kwargs["embed"]
            self.assertIn("Đã đồng bộ lệnh Slash Global thành công", embed.title)
            self.assertIn(str(slash_count), embed.description)
            self.assertIn("1363104385135153192", embed.description)
            self.assertEqual(len(self.bot.tree.get_commands()), slash_count)

        # 5. /help displays sync under [Owner BOT] for BOTH Guild Owner & Owner BOT
        self.assertEqual(
            (await help_cog._visible_commands(guild_owner))["sync"].badge,
            "[Owner BOT]",
        )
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
            "event-manager add",
            "event-manager remove",
            "event-manager list",
        ):
            self.assertNotIn(owner_cmd, vis_em)

        vis_owner = await help_cog._visible_commands(guild_owner)
        self.assertEqual(vis_owner["gconfig"].badge, "[Event Manager]")
        for owner_cmd in (
            "event-manager add",
            "event-manager remove",
            "event-manager list",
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
            ("mlb", "lootbox"),
            ("mnoi hi", "noi"),
            ("mtts hi", "noi"),
            ("mvai", "voiceai"),
            ("mhoivoice hi", "askvoice"),
            ("mbotsay hi", "say"),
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
            await help_cog.help_command.callback(help_cog, h_ctx, command_name=query)
            view = h_ctx.send.await_args.kwargs["view"]
            self.assertIn(expected, extract_v2_text(view))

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
            info_kwargs = ctx.send.await_args.kwargs
            self.assertNotIn("embed", info_kwargs)
            self.assertNotIn("content", info_kwargs)
            info_view = info_kwargs["view"]
            self.assertIsInstance(info_view, discord.ui.LayoutView)
            info_text = extract_v2_text(info_view)
            self.assertIn(guild.name, info_text)
            self.assertIn("📊 THÔNG TIN MÁY CHỦ", info_text)
            self.assertIn(f"`{guild.id}`", info_text)
            self.assertIn("<@99>", info_text)
            self.assertIn("Con người: **3**", info_text)
            self.assertIn("Bot: **1**", info_text)
            self.assertIn("Kênh chữ: **1**", info_text)
            self.assertIn("4** vai trò", info_text)
            self.assertIn("Cấp 0", info_text)
            self.assertIn("Đang tắt", info_text)
            self.assertIn(member.display_name, info_text)
            info_thumb = next(
                c for c in info_view.walk_children() if isinstance(c, discord.ui.Thumbnail)
            )
            self.assertEqual(info_thumb.media.url, fake_icon.url)
            info_banner = next(
                c for c in info_view.walk_children() if isinstance(c, discord.ui.MediaGallery)
            )
            self.assertEqual(info_banner.items[0].media.url, fake_banner.url)

            # Active Panic Mode reflected in Moonys Security section
            await self.bot.db.save(LockdownSnapshot(guild.id))
            ctx2 = MagicMock(spec=commands.Context)
            ctx2.bot = self.bot
            ctx2.guild = guild
            ctx2.channel = channel
            ctx2.author = member
            ctx2.interaction = None
            ctx2.send = AsyncMock()
            await util_cog.serverinfo.callback(util_cog, ctx2)
            self.assertIn("Đang bật", extract_v2_text(ctx2.send.await_args.kwargs["view"]))

        # /help Utility & Economy categories display compact shortcuts (`msi`, `mb`, `md`, `mcf`)
        h_ctx = MagicMock(spec=commands.Context)
        h_ctx.guild = guild
        h_ctx.author = member
        h_ctx.channel = channel
        h_ctx.interaction = None
        h_msg = MagicMock(spec=discord.Message)
        h_msg.edit = AsyncMock()
        h_ctx.send = AsyncMock(return_value=h_msg)
        await help_cog.help_command.callback(help_cog, h_ctx, command_name=None)
        h_view = h_ctx.send.await_args.kwargs["view"]
        h_select = h_view.select

        inter = MagicMock(spec=discord.Interaction)
        inter.user = member
        inter.message = h_view.message
        inter.response.edit_message = AsyncMock()
        h_select._values = ["utility"]
        await h_select.callback(inter)
        util_text = extract_v2_text(inter.response.edit_message.await_args.kwargs["view"])
        self.assertIn("`/serverinfo`", util_text)
        self.assertIn("`msi`", util_text)

        h_select._values = ["economy"]
        await h_select.callback(inter)
        econ_text = extract_v2_text(inter.response.edit_message.await_args.kwargs["view"])
        self.assertIn("`mb`", econ_text)
        self.assertIn("`md`", econ_text)
        self.assertIn("`mcf`", econ_text)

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
            self.assertIn("view", mock_test_send.await_args.kwargs)
            self.assertNotIn("embed", mock_test_send.await_args.kwargs)
            self.assertNotIn("content", mock_test_send.await_args.kwargs)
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

            # Human join triggers auto-roles (only missing role_staff) + Welcome 1 (Components V2) + Welcome 2 (Plain Text)
            await greeter_cog.on_member_join(member_target)
            mock_auto_roles.assert_awaited_once()
            self.assertEqual(mock_auto_roles.await_args.args, (role_staff,))
            self.assertEqual([ch_id for ch_id, _ in sent_by_channel], [201, 202])
            w1_kwargs = sent_by_channel[0][1]
            w2_kwargs = sent_by_channel[1][1]
            self.assertNotIn("embed", w1_kwargs)
            self.assertNotIn("content", w1_kwargs)
            w1_view = w1_kwargs["view"]
            self.assertIsInstance(w1_view, discord.ui.LayoutView)
            w1_banner = next(
                c for c in w1_view.walk_children() if isinstance(c, discord.ui.MediaGallery)
            )
            self.assertEqual(
                w1_banner.items[0].media.url, "https://cdn.example.com/welcome.gif"
            )
            self.assertIn(f"<@{member_target.id}>", extract_v2_text(w1_view))
            self.assertTrue(w1_kwargs["allowed_mentions"].users)
            self.assertNotIn("embed", w2_kwargs)
            self.assertIn(f"<@{member_target.id}>", w2_kwargs["content"])

            # Human leave triggers Goodbye Components V2 in channel 203
            sent_by_channel.clear()
            await greeter_cog.on_member_remove(member_target)
            self.assertEqual([ch_id for ch_id, _ in sent_by_channel], [203])
            bye_kwargs = sent_by_channel[0][1]
            self.assertNotIn("embed", bye_kwargs)
            self.assertNotIn("content", bye_kwargs)
            self.assertIn(
                member_target.display_name, extract_v2_text(bye_kwargs["view"])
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

        # 2. /setbal locked to Bot Admin / Owner Server / Owner BOT; supports set, add, remove (negative debt)
        with self.assertRaises(RankDenied) as sb_err:
            await econ_cog.setbal.callback(
                econ_cog, _make_ctx(member_a), member_b, "set", 500
            )
        self.assertEqual(sb_err.exception.rank, "Bot Admin")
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
            (await self.bot.db.get(UserEconomy, guild.id, member_b.id)).balance, -3750
        )
        self.assertIn("-5,000", extract_v2_text(sb3.send.await_args.kwargs["view"]))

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
        self.assertEqual(owner_vis["setbal"].badge, "[Bot Admin]")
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
        self.assertEqual(
            set(treo_cmd.aliases), {"treo", "treovoice", "join247", "247"}
        )
        self.assertEqual(set(roi_cmd.aliases), {"roi", "roivoice", "leave247"})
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
            sent_view = t_ctx.send.await_args.kwargs["view"]
            self.assertIsInstance(sent_view, discord.ui.LayoutView)
            rendered = " ".join(
                getattr(child, "content", "")
                for item in sent_view.children
                for child in getattr(item, "children", [item])
            )
            self.assertIn("Đã bật treo phòng thoại 24/7", rendered)
            self.assertIn("<#250>", rendered)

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
            left_view = r_ctx.send.await_args.kwargs["view"]
            self.assertIsInstance(left_view, discord.ui.LayoutView)
            left_rendered = " ".join(
                getattr(child, "content", "")
                for item in left_view.children
                for child in getattr(item, "children", [item])
            )
            self.assertIn("Đã rời phòng thoại", left_rendered)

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
            self.assertTrue(r_kwargs["mention_author"])
            self.assertIs(r_kwargs["allowed_mentions"].users, True)
            self.assertIs(r_kwargs["allowed_mentions"].roles, True)
            self.assertFalse(r_kwargs["allowed_mentions"].everyone)
            self.assertTrue(r_kwargs["allowed_mentions"].replied_user)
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
        await help_cog.help_command.callback(help_cog, reg_help_ctx, command_name=None)
        reg_view = reg_help_ctx.send.await_args.kwargs["view"]
        reg_select = reg_view.select
        reg_select._values = ["utility"]
        reg_inter = _make_inter(member_a)
        reg_inter.message = reg_view.message
        await reg_select.callback(reg_inter)
        reg_util_text = extract_v2_text(
            reg_inter.response.edit_message.await_args.kwargs["view"]
        )
        for user_cmd in (
            "birthday view",
            "birthday set",
            "birthday list",
            "birthday remove",
        ):
            self.assertIn(f"`/{user_cmd}`", reg_util_text)
        self.assertNotIn("`/birthday config`", reg_util_text)

        owner_help_ctx = _make_ctx(guild_owner)
        owner_help_ctx.channel = announce_channel
        await help_cog.help_command.callback(help_cog, owner_help_ctx, command_name=None)
        owner_view = owner_help_ctx.send.await_args.kwargs["view"]
        owner_select = owner_view.select
        owner_select._values = ["utility"]
        owner_inter = _make_inter(guild_owner)
        owner_inter.message = owner_view.message
        await owner_select.callback(owner_inter)
        owner_util_text = extract_v2_text(
            owner_inter.response.edit_message.await_args.kwargs["view"]
        )
        self.assertIn("`/birthday config`", owner_util_text)
        self.assertIn("[Owner Server]", owner_util_text)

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
        await help_cog.help_command.callback(help_cog, reg_help, command_name=None)
        reg_view = reg_help.send.await_args.kwargs["view"]
        reg_sel = reg_view.select
        reg_sel._values = ["utility"]
        reg_inter = MagicMock(spec=discord.Interaction)
        reg_inter.user = member_regular
        reg_inter.message = reg_view.message
        reg_inter.response.edit_message = AsyncMock()
        await reg_sel.callback(reg_inter)
        reg_desc = extract_v2_text(
            reg_inter.response.edit_message.await_args.kwargs["view"]
        )
        self.assertNotIn("`/steal`", reg_desc)
        self.assertNotIn("`/steal-sticker`", reg_desc)

        owner_detail = _make_ctx(guild_owner)
        await help_cog.help_command.callback(help_cog, owner_detail, command_name="steal")
        detail_text = extract_v2_text(owner_detail.send.await_args.kwargs["view"])
        self.assertIn("Quản lý Emoji & Sticker", detail_text)
        self.assertIn("cuopemoji", detail_text)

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
        await help_cog.help_command.callback(help_cog, mod_detail, command_name="teleport")
        self.assertIn(
            "Di chuyển Thành viên Voice",
            extract_v2_text(mod_detail.send.await_args.kwargs["view"]),
        )
        guild.get_role(102)._permissions = 0

    async def test_bot_nickname_enforcement_events_command_and_help(self) -> None:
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
        self.assertFalse(info.has_slash)
        self.assertTrue(info.has_prefix)
        self.assertEqual(info.rank, "OWNER_SERVER")
        self.assertEqual(info.badge, "[Owner Server]")
        self.assertFalse(await can_view_command(self.bot, info, regular_member))
        self.assertTrue(await can_view_command(self.bot, info, owner_member))
        reg_help = await help_cog._visible_commands(regular_member)
        own_help = await help_cog._visible_commands(owner_member)
        self.assertNotIn("botnick", reg_help)
        self.assertIn("botnick", own_help)


class ActivityEntryPointSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_global_sync_preserves_primary_entry_point_type_4_and_avoids_50240(
        self,
    ) -> None:
        bot = Moonys(Settings("offline", "!", "", "test", Path(":memory:"), None))
        async with bot:
            with patch.object(bot.tree, "sync", AsyncMock(return_value=[])):
                await bot.setup_hook()

            slash_count = len(bot.tree.get_commands())
            self.assertLessEqual(slash_count, 100)

            app_id = 999888777
            launch_entry_point: dict[str, Any] = {
                "id": "1330000000000000001",
                "application_id": str(app_id),
                "version": "1330000000000000002",
                "type": 4,
                "name": "launch",
                "description": "",
                "handler": 2,
                "contexts": [0, 1, 2],
                "integration_types": [0, 1],
            }
            duplicate_launch: dict[str, Any] = {
                **launch_entry_point,
                "id": "1330000000000000099",
                "name": "Launch",
            }
            stale_slash_command: dict[str, Any] = {
                "id": "1330000000000000005",
                "application_id": str(app_id),
                "type": 1,
                "name": "obsolete-removed-cmd",
                "description": "old",
            }

            async def _fake_bulk_upsert(
                target_app_id: int, *, payload: list[dict[str, Any]]
            ) -> list[dict[str, Any]]:
                self.assertEqual(target_app_id, app_id)
                return [
                    {
                        "id": str(entry.get("id") or (10_000 + idx)),
                        "application_id": str(target_app_id),
                        "type": entry.get("type", 1),
                        "name": entry["name"],
                        "description": entry.get("description") or "",
                    }
                    for idx, entry in enumerate(payload)
                ]

            with (
                patch.object(Moonys, "application_id", property(lambda _: app_id)),
                patch.object(
                    bot.http,
                    "get_global_commands",
                    AsyncMock(
                        return_value=[
                            stale_slash_command,
                            launch_entry_point,
                            duplicate_launch,
                        ]
                    ),
                ) as mock_get_global,
                patch.object(
                    bot.http,
                    "bulk_upsert_global_commands",
                    AsyncMock(side_effect=_fake_bulk_upsert),
                ) as mock_bulk_global,
                patch.object(
                    bot.http,
                    "bulk_upsert_guild_commands",
                    AsyncMock(return_value=[]),
                ) as mock_bulk_guild,
            ):
                cleared_guilds, synced = await bot.sync_commands()

                self.assertEqual(cleared_guilds, [DEFAULT_TARGET_GUILD_ID])
                mock_bulk_guild.assert_awaited_once_with(
                    app_id, DEFAULT_TARGET_GUILD_ID, payload=[]
                )
                mock_get_global.assert_awaited_once_with(app_id)
                mock_bulk_global.assert_awaited_once()

                sent_payload = mock_bulk_global.await_args.kwargs["payload"]
                self.assertEqual(len(sent_payload), slash_count + 1)

                type_4_entries = [
                    item for item in sent_payload if item.get("type") == 4
                ]
                self.assertEqual(len(type_4_entries), 1)
                self.assertEqual(type_4_entries[0]["name"], "launch")
                self.assertEqual(type_4_entries[0]["handler"], 2)
                self.assertEqual(
                    type_4_entries[0]["id"], launch_entry_point["id"]
                )

                sent_names = [item["name"] for item in sent_payload]
                self.assertNotIn("obsolete-removed-cmd", sent_names)
                self.assertEqual(len(synced), slash_count + 1)
                self.assertLessEqual(len(bot.tree.get_commands()), 100)

                # Guild-specific sync continues working without touching global commands
                mock_get_global.reset_mock()
                mock_bulk_global.reset_mock()
                mock_bulk_guild.reset_mock()
                guild_synced = await bot.tree.sync(
                    guild=discord.Object(id=DEFAULT_TARGET_GUILD_ID)
                )
                self.assertEqual(guild_synced, [])
                mock_get_global.assert_not_awaited()
                mock_bulk_global.assert_not_awaited()
                mock_bulk_guild.assert_awaited_once_with(
                    app_id, DEFAULT_TARGET_GUILD_ID, payload=[]
                )

