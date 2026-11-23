from __future__ import annotations

import sqlite3
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.antiscam import Antiscam
from bot.cogs.quarantine import Quarantine
from bot.cogs.security import ACTIONS, Security
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.adapter import open_repository
from bot.database.models import GuildConfig, LockdownSnapshot, QuarantineSnapshot
from bot.main import Moonys
from bot.services.lockdown import Lockdown, capture
from bot.ui.security_panel_v2 import SecurityPanelView, ThresholdModal
from bot.utils.discord_io import Problem
from bot.utils.security_helpers import DEFAULT_BOT_OWNER_ID


def role(role_id: int, **permissions: bool) -> MagicMock:
    result = MagicMock(spec=discord.Role)
    result.id = role_id
    result.permissions = discord.Permissions(**permissions)
    result.is_default.return_value = False
    result.is_assignable.return_value = True
    return result


class SecurityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.settings = Settings(
            "offline",
            "m!",
            "",
            "test",
            Path(":memory:"),
            None,
            owner_id=DEFAULT_BOT_OWNER_ID,
        )
        self.db = await open_repository(self.settings)
        self.addAsyncCleanup(self.db.close)
        self.bot = Moonys(self.settings, db=self.db)
        self.bot.owner_id = DEFAULT_BOT_OWNER_ID
        self.security = Security(self.bot)
        self.addAsyncCleanup(self.security.cog_unload)
        self.guild = MagicMock(spec=discord.Guild, id=ALLOWED_GUILD_ID, owner_id=99)
        self.guild.owner = None
        self.guild.me = SimpleNamespace(
            id=500,
            top_role=100,
            guild_permissions=discord.Permissions(
                view_audit_log=True, manage_roles=True
            ),
        )
        self.guild.get_member.return_value = None
        self.guild.guild_permissions = discord.Permissions.all()
        self.guild.vanity_url_code = "moonys"
        self.guild.default_role = role(ALLOWED_GUILD_ID, view_channel=True)

    def member(self, user_id: int, *, days: int = 30, bot: bool = False) -> MagicMock:
        member = MagicMock(spec=discord.Member, id=user_id, bot=bot)
        member.guild = self.guild
        member.created_at = discord.utils.utcnow() - timedelta(days=days)
        member.joined_at = discord.utils.utcnow()
        member.top_role = 10
        member.roles = []
        member.guild_permissions = discord.Permissions.none()
        return member

    def entry(
        self,
        entry_id: int,
        action: discord.AuditLogAction,
        actor: int,
        target: int = 300,
        *,
        age: int = 0,
    ) -> discord.AuditLogEntry:
        entry = MagicMock(spec=discord.AuditLogEntry)
        entry.id, entry.action, entry.guild, entry.user_id = (
            entry_id,
            action,
            self.guild,
            actor,
        )
        entry.target = discord.Object(target)
        entry.created_at = discord.utils.utcnow() - timedelta(seconds=age)
        entry.before = SimpleNamespace()
        entry.after = SimpleNamespace()
        return entry

    async def test_anti_nuke_deduplicates_and_counts_only_audited_actions(self) -> None:
        actor = self.member(42)
        dangerous = role(10, manage_channels=True)
        ordinary = role(11, send_messages=True)
        actor.roles = [dangerous, ordinary]
        self.guild.get_member.side_effect = {42: actor}.get
        entries = [
            self.entry(1, ACTIONS.channel_delete, 42),
            self.entry(2, ACTIONS.kick, 42),
            self.entry(3, ACTIONS.ban, 42),
            self.entry(4, ACTIONS.webhook_create, 42),
        ]
        with patch.object(self.security, "send_alert", new_callable=AsyncMock) as alert:
            for event in (
                entries[0],
                entries[0],
                self.entry(9, ACTIONS.ban, 42, age=11),
                entries[1],
            ):
                await self.security.on_audit_log_entry_create(event)
            actor.remove_roles.assert_not_awaited()
            for event in entries[2:]:
                await self.security.on_audit_log_entry_create(event)
            alert.assert_awaited_once()
        actor.remove_roles.assert_awaited_once_with(
            dangerous, reason="Moonys Anti-Nuke", atomic=True
        )
        actor.kick.assert_not_awaited()

    async def test_trusted_actors_do_not_trip_anti_nuke(self) -> None:
        await self.db.configure(
            self.guild.id,
            nuke_limit=1,
            trusted_bot_ids=[72],
            whitelisted_user_ids=[43],
            trusted_roles=[61],
        )
        trusted_member = self.member(45)
        trusted_member.roles = [role(61)]
        self.guild.get_member.side_effect = {45: trusted_member}.get
        with patch.object(
            self.security, "contain_actor", new_callable=AsyncMock
        ) as contain:
            for index, uid in enumerate(
                (self.guild.owner_id, DEFAULT_BOT_OWNER_ID, 500, 72, 43, 45)
            ):
                await self.security.on_audit_log_entry_create(
                    self.entry(index, ACTIONS.ban, uid)
                )
            contain.assert_not_awaited()
            await self.db.configure(self.guild.id, anti_nuke_enabled=False)
            await self.security.on_audit_log_entry_create(
                self.entry(9, ACTIONS.role_delete, 42)
            )
            contain.assert_not_awaited()

    async def test_unauthorized_bot_requires_audit_and_does_not_double_handle(
        self,
    ) -> None:
        bot_member = self.member(80, bot=True)
        config = GuildConfig(self.guild.id)
        with (
            patch.object(
                self.security, "contain_actor", AsyncMock(return_value="handled")
            ) as contain,
            patch.object(self.security, "send_alert", new_callable=AsyncMock),
        ):
            await self.security.guard_bot_entry(
                bot_member,
                self.entry(1, ACTIONS.bot_add, self.guild.owner_id, 80),
                config,
            )
            bot_member.kick.assert_not_awaited()
            incident = self.entry(2, ACTIONS.bot_add, 42, 80)
            await self.security.guard_bot_entry(bot_member, incident, config)
            await self.security.guard_bot_entry(bot_member, incident, config)
            bot_member.kick.assert_awaited_once()
            contain.assert_awaited_once()
            self.assertEqual(contain.await_args.args[2], 42)
            self.assertTrue(contain.await_args.kwargs["all_roles"])

    async def test_raid_uses_join_window_and_kicks_only_young_accounts(self) -> None:
        await self.db.configure(
            self.guild.id,
            join_limit=3,
            join_window=15,
            age_days=7,
            whitelisted_user_ids=[14],
        )
        old, young, youngest, trusted = [
            self.member(uid, days=age)
            for uid, age in ((11, 50), (12, 2), (13, 1), (14, 1))
        ]
        self.guild.get_member.side_effect = {
            item.id: item for item in (old, young, youngest, trusted)
        }.get

        async def apply(
            guild: discord.Guild,
            enable: bool,
            reason: str,
            incident: int,
            **kwargs: int,
        ):
            result = LockdownSnapshot(
                guild.id, incident=incident, ends_at=kwargs["ends_at"]
            )
            await self.db.save(result)
            return result, "active"

        with (
            patch.object(
                self.security.lockdown, "apply", AsyncMock(side_effect=apply)
            ) as lock,
            patch.object(self.security, "schedule_expiry") as schedule,
            patch.object(self.security, "send_alert", new_callable=AsyncMock) as alert,
        ):
            for member in (old, trusted, young):
                await self.security.on_member_join(member)
            lock.assert_not_awaited()
            await self.security.on_member_join(youngest)
            lock.assert_awaited_once()
            schedule.assert_called_once()
            alert.assert_awaited_once()
            await self.security.on_member_join(young)
            young.kick.assert_awaited_once()
            young.joined_at += timedelta(seconds=1)
            await self.security.on_member_join(young)
        old.kick.assert_not_awaited()
        trusted.kick.assert_not_awaited()
        self.assertEqual(young.kick.await_count, 2)
        youngest.kick.assert_awaited_once()

    async def test_onboarding_error_is_skipped_without_retry(self) -> None:
        channel = MagicMock(spec=discord.TextChannel, id=800)
        channel.guild, channel.overwrites, channel.permissions_synced = (
            self.guild,
            {},
            False,
        )
        channel.edit.side_effect = discord.HTTPException(
            SimpleNamespace(status=400, reason="Bad Request"),
            {"code": 350003, "message": "Onboarding channel"},
        )
        self.guild.me.guild_permissions = discord.Permissions.all()
        snapshot = LockdownSnapshot(
            self.guild.id, channels={"800": capture(channel)}, global_role_changed=False
        )
        lock = Lockdown(self.bot)
        await lock.channel(channel, snapshot, True)
        await lock.channel(channel, snapshot, True)
        await lock.channel(channel, snapshot, False)
        channel.edit.assert_awaited_once()
        self.assertTrue(
            (await self.db.find(LockdownSnapshot, self.guild.id)).channels["800"][
                "skipped"
            ]
        )

    async def test_quarantine_snapshots_before_edit_and_restores_view_and_roles(
        self,
    ) -> None:
        member = self.member(42)
        held, isolation = role(10, send_messages=True), role(30)
        member.roles = [held]
        self.guild.fetch_member.return_value = member
        self.guild.get_role.side_effect = {held.id: held, isolation.id: isolation}.get
        await self.db.configure(self.guild.id, quarantine_role=isolation.id)
        channel = MagicMock(spec=discord.TextChannel, id=900)
        channel.permissions_synced = False
        self.guild.channels = [channel]
        self.guild.categories = []
        self.guild.get_channel.side_effect = {channel.id: channel}.get
        channel.overwrites_for.return_value = discord.PermissionOverwrite(
            view_channel=True, embed_links=False
        )

        async def deny(
            target: discord.Member,
            *,
            overwrite: discord.PermissionOverwrite,
            reason: str,
        ) -> None:
            snapshot = await self.db.find(QuarantineSnapshot, self.guild.id, member.id)
            self.assertEqual(snapshot.roles, [held.id])
            self.assertIs(snapshot.member_views["900"], True)
            self.assertIs(overwrite.view_channel, False)
            self.assertIs(overwrite.embed_links, False)

        channel.set_permissions.side_effect = deny
        cog = Quarantine(self.bot)
        await cog.isolate(member, "test case")
        member.edit.assert_awaited_once()
        self.assertEqual(member.edit.await_args.kwargs["roles"], [isolation])
        snapshot = await self.db.find(QuarantineSnapshot, self.guild.id, member.id)
        self.assertEqual(snapshot.phase, "open")

        member.roles = [isolation]
        channel.overwrites_for.return_value = discord.PermissionOverwrite(
            view_channel=False, embed_links=False
        )
        channel.set_permissions.side_effect = None
        await cog.release(member, snapshot)
        self.assertEqual(member.edit.await_args.kwargs["roles"], [held])
        self.assertTrue(
            channel.set_permissions.await_args.kwargs["overwrite"].view_channel
        )
        self.assertFalse(
            channel.set_permissions.await_args.kwargs["overwrite"].embed_links
        )
        self.assertIsNone(
            await self.db.find(QuarantineSnapshot, self.guild.id, member.id)
        )

    async def test_antiscam_checks_invites_and_respects_trusted_users_and_toggle(
        self,
    ) -> None:
        member = self.member(42)
        message = SimpleNamespace(
            guild=self.guild,
            author=member,
            channel=SimpleNamespace(id=88),
            id=123,
            webhook_id=None,
            content="discord.gg/other",
            message_snapshots=[],
            mention_everyone=False,
            attachments=[],
            components=[],
            embeds=[],
            delete=AsyncMock(),
        )
        cog = Antiscam(self.bot)
        with (
            patch.object(
                self.bot,
                "fetch_invite",
                AsyncMock(return_value=SimpleNamespace(guild=SimpleNamespace(id=5))),
            ) as fetch,
            patch.object(cog, "_contain_member", new_callable=AsyncMock) as contain,
        ):
            await cog.on_message(message)
            fetch.assert_awaited_once_with(
                "other", with_counts=False, with_expiration=False
            )
            message.delete.assert_awaited_once()
            contain.assert_awaited_once()
            await self.db.configure(self.guild.id, whitelisted_user_ids=[42])
            message.content, message.mention_everyone = "@everyone", True
            await cog.on_message(message)
            contain.assert_awaited_once()
            await self.db.configure(
                self.guild.id, whitelisted_user_ids=[], anti_scam_enabled=False
            )
            await cog.on_message(message)
            contain.assert_awaited_once()
            await self.db.configure(self.guild.id, anti_scam_enabled=True)
            await cog.on_message(message)
            self.assertEqual(contain.await_count, 2)

    async def test_panel_is_v2_and_checks_owner_and_guild(self) -> None:
        config = await self.db.config(self.guild.id)
        panel = SecurityPanelView(self.bot, ALLOWED_GUILD_ID, 99, config)
        self.assertIsInstance(panel.children[0], discord.ui.Container)
        self.assertEqual(
            set(ThresholdModal(panel, config).fields),
            {"join_limit", "join_window", "age_days", "nuke_limit"},
        )
        interaction = MagicMock(
            spec=discord.Interaction, guild=self.guild, user=self.member(99)
        )
        self.assertTrue(await panel.interaction_check(interaction))
        interaction.user = self.member(43)
        with self.assertRaises(Problem):
            await panel.interaction_check(interaction)
        with (
            patch.object(
                self.bot, "_try_sync_target_guild", new_callable=AsyncMock
            ) as sync,
            patch("bot.utils.command_tree.failure", new_callable=AsyncMock) as send,
        ):
            other = MagicMock(spec=discord.Guild, id=321)
            await self.bot.on_guild_join(other)
            sync.assert_not_awaited()
            interaction.guild_id = other.id
            self.assertFalse(await self.bot.tree.interaction_check(interaction))
            send.assert_awaited_once()
            await self.bot.on_guild_join(self.guild)
            sync.assert_awaited_once()


class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_legacy_guild_config_and_snapshot(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "old.db"
            settings = Settings("offline", "m!", "", "test", path, None)
            repo = await open_repository(settings)
            await repo.close()
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute(
                    "INSERT INTO records (bucket,guild,id,score,body) VALUES (?,?,?,?,?)",
                    (
                        "config",
                        123,
                        0,
                        0,
                        '{"guild_id":123,"logs":456,"security_initialized":true,"security_member_role_id":987}',
                    ),
                )
                conn.execute(
                    "INSERT INTO records (bucket,guild,id,score,body) VALUES (?,?,?,?,?)",
                    (
                        "case",
                        123,
                        42,
                        0,
                        '{"guild_id":123,"id":42,"roles":[100],"room":200,"phase":"open"}',
                    ),
                )
            repo = await open_repository(settings)
            try:
                cfg = await repo.configure(123, anti_raid_enabled=False)
                self.assertEqual(cfg.logs, 456)
                self.assertFalse(cfg.anti_raid_enabled)
                self.assertTrue(cfg.anti_nuke_enabled and cfg.anti_scam_enabled)
                old = await repo.find(QuarantineSnapshot, 123, 42)
                self.assertEqual(
                    (old.roles, old.room, old.full_isolation), ([100], 200, False)
                )
            finally:
                await repo.close()
