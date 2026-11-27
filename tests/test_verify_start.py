from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord

from bot.cogs.greeter import Greeter
from bot.cogs.verify_start import (
    CaptchaVerifyModal,
    VerifyGateButton,
    classify_channel_lock_action,
    is_strip_exempt_member,
    validate_verify_member_role,
)
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.models import GuildConfig
from bot.main import Moonys
from bot.ui.verify_start_v2 import build_static_v2_notice
from bot.utils.discord_io import Problem
from bot.utils.i18n import t


def _user_data(user_id: int, name: str = "User") -> dict[str, object]:
    return {
        "id": str(user_id),
        "username": name,
        "avatar": None,
        "discriminator": "0001",
    }


class VerifyGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(Settings("offline", "!", "", "test", Path(":memory:"), None))
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot._connection.user = discord.ClientUser(
            state=self.bot._connection, data=_user_data(500)
        )
        self.guild = discord.Guild(
            state=self.bot._connection,
            data={
                "id": str(ALLOWED_GUILD_ID),
                "name": "Moonys",
                "owner_id": "99",
                "member_count": 2,
                "members": [
                    {"user": _user_data(500), "roles": [], "flags": 0},
                    {"user": _user_data(99), "roles": [], "flags": 0},
                ],
                "roles": [
                    {
                        "id": str(ALLOWED_GUILD_ID),
                        "name": "@everyone",
                        "permissions": str(
                            discord.Permissions(
                                view_channel=True, send_messages=True
                            ).value
                        ),
                    }
                ],
                "channels": [],
            },
        )
        self.bot._connection._guilds[ALLOWED_GUILD_ID] = self.guild
        self.bot_top_role = self._create_mock_role(999, "BotRole", position=50)
        self.fake_me = MagicMock(spec=discord.Member)
        self.fake_me.top_role = self.bot_top_role
        self.me_patcher = patch.object(
            discord.Guild, "me", new_callable=PropertyMock, return_value=self.fake_me
        )
        self.me_patcher.start()
        self.addCleanup(self.me_patcher.stop)

    def _create_mock_role(
        self,
        role_id: int = 100,
        name: str = "Member",
        *,
        default: bool = False,
        managed: bool = False,
        tags: object | None = None,
        position: int = 5,
        **perms: bool,
    ) -> MagicMock:
        role = MagicMock(spec=discord.Role)
        role.id = role_id
        role.name = name
        role.is_default.return_value = default
        role.managed = managed
        role.tags = tags
        role.position = position
        role.__ge__ = lambda s, o: s.position >= (getattr(o, "position", 0))

        p = discord.Permissions.none()
        for perm, val in perms.items():
            setattr(p, perm, val)
        role.permissions = p
        return role

    def test_validate_verify_member_role(self) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 123456789
        me = MagicMock(spec=discord.Member)
        me.top_role = self._create_mock_role(999, "BotRole", position=50)
        guild.me = me
        everyone = self._create_mock_role(123456789, "@everyone", default=True, position=0)
        guild.default_role = everyone

        # 1. Reject None
        with self.assertRaises(Problem):
            validate_verify_member_role(guild, None)

        # 2. Reject @everyone
        with self.assertRaises(Problem):
            validate_verify_member_role(guild, everyone)

        # 3. Reject managed
        managed_role = self._create_mock_role(101, "Managed", managed=True)
        with self.assertRaises(Problem):
            validate_verify_member_role(guild, managed_role)

        # 4. Reject tags
        tagged_role = self._create_mock_role(102, "Tagged", tags=MagicMock())
        with self.assertRaises(Problem):
            validate_verify_member_role(guild, tagged_role)

        # 5. Reject role >= guild.me.top_role
        high_role = self._create_mock_role(103, "HighRole", position=60)
        with self.assertRaises(Problem):
            validate_verify_member_role(guild, high_role)

        # 6. Reject dangerous permissions
        dangerous_flags = [
            {"administrator": True},
            {"manage_guild": True},
            {"manage_roles": True},
            {"manage_channels": True},
            {"ban_members": True},
            {"kick_members": True},
            {"manage_webhooks": True},
        ]
        for flag in dangerous_flags:
            bad_role = self._create_mock_role(104, "BadPerm", position=10, **flag)
            with self.assertRaises(Problem):
                validate_verify_member_role(guild, bad_role)

        # 7. Valid role returns role
        clean_role = self._create_mock_role(105, "Verified Member", position=10)
        self.assertEqual(validate_verify_member_role(guild, clean_role), clean_role)

    def test_classify_channel_lock_action(self) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 123456789
        everyone = MagicMock(spec=discord.Role)
        everyone.id = guild.id
        guild.default_role = everyone

        cfg = GuildConfig(
            guild_id=guild.id,
            logs=111,
            alerts=222,
            trap=333,
            room=444,
            verify_exempt_channel_ids=[555, 666],
        )

        cat = MagicMock(spec=discord.CategoryChannel)
        cat.id = 666
        child_chan = MagicMock(spec=discord.TextChannel)
        child_chan.id = 777
        cat.channels = [child_chan]

        def get_channel_side_effect(cid: int) -> MagicMock | None:
            if cid == 666:
                return cat
            return None

        guild.get_channel.side_effect = get_channel_side_effect

        # 1. Exempt: verify_channel_id
        v_chan = MagicMock(spec=discord.TextChannel)
        v_chan.id = 999
        self.assertEqual(
            classify_channel_lock_action(guild, v_chan, cfg, 999),
            "SKIP_EXEMPT",
        )

        # 2. Exempt: configured channel IDs (logs, alerts, trap, room)
        for cid in (111, 222, 333, 444, 555):
            c = MagicMock(spec=discord.TextChannel)
            c.id = cid
            self.assertEqual(
                classify_channel_lock_action(guild, c, cfg, 999),
                "SKIP_EXEMPT",
            )

        # 3. Exempt: child of category 666
        self.assertEqual(
            classify_channel_lock_action(guild, child_chan, cfg, 999),
            "SKIP_EXEMPT",
        )

        # 4. Already private: view_channel is False
        private_chan = MagicMock(spec=discord.TextChannel)
        private_chan.id = 888
        ow = discord.PermissionOverwrite(view_channel=False)
        private_chan.overwrites_for.return_value = ow
        self.assertEqual(
            classify_channel_lock_action(guild, private_chan, cfg, 999),
            "SKIP_ALREADY_PRIVATE",
        )

        # 5. Lock for verify: public channel
        public_chan = MagicMock(spec=discord.TextChannel)
        public_chan.id = 889
        public_ow = discord.PermissionOverwrite(view_channel=None)
        public_chan.overwrites_for.return_value = public_ow
        self.assertEqual(
            classify_channel_lock_action(guild, public_chan, cfg, 999),
            "LOCK_FOR_VERIFY",
        )

    def test_is_strip_exempt_member(self) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 123456789
        guild.owner_id = 99999
        me = MagicMock(spec=discord.Member)
        me.top_role = self._create_mock_role(10, "BotTopRole", position=50)
        guild.me = me

        cfg = GuildConfig(guild_id=guild.id, whitelisted_user_ids=[77777])

        # 1. Bot member
        bot_member = MagicMock(spec=discord.Member)
        bot_member.id = 11111
        bot_member.bot = True
        self.assertTrue(is_strip_exempt_member(guild, bot_member, cfg, 88888))

        # 2. Guild owner
        owner_member = MagicMock(spec=discord.Member)
        owner_member.id = 99999
        owner_member.bot = False
        self.assertTrue(is_strip_exempt_member(guild, owner_member, cfg, 88888))

        # 3. Bot owner_id
        bot_owner = MagicMock(spec=discord.Member)
        bot_owner.id = 88888
        bot_owner.bot = False
        self.assertTrue(is_strip_exempt_member(guild, bot_owner, cfg, 88888))

        # 4. Administrator member
        admin_member = MagicMock(spec=discord.Member)
        admin_member.id = 22222
        admin_member.bot = False
        admin_perms = discord.Permissions(administrator=True)
        admin_member.guild_permissions = admin_perms
        self.assertTrue(is_strip_exempt_member(guild, admin_member, cfg, 88888))

        # 5. Whitelisted user
        wl_member = MagicMock(spec=discord.Member)
        wl_member.id = 77777
        wl_member.bot = False
        wl_member.guild_permissions = discord.Permissions.none()
        self.assertTrue(is_strip_exempt_member(guild, wl_member, cfg, 88888))

        # 6. Higher/equal role than bot
        high_member = MagicMock(spec=discord.Member)
        high_member.id = 33333
        high_member.bot = False
        high_member.guild_permissions = discord.Permissions.none()
        high_member.top_role = self._create_mock_role(20, "Role60", position=60)
        self.assertTrue(is_strip_exempt_member(guild, high_member, cfg, 88888))

        # 7. Normal member -> False
        normal_member = MagicMock(spec=discord.Member)
        normal_member.id = 44444
        normal_member.bot = False
        normal_member.guild_permissions = discord.Permissions.none()
        normal_member.top_role = self._create_mock_role(5, "Role5", position=5)
        self.assertFalse(is_strip_exempt_member(guild, normal_member, cfg, 88888))

    async def test_persistent_verify_gate_button_button_mode(self) -> None:
        guild = self.guild
        member_role = self._create_mock_role(1001, "Member", position=5)

        await self.bot.db.configure(
            guild.id,
            verify_initialized=True,
            verify_member_role_id=member_role.id,
            verify_mode="button",
        )

        member = MagicMock(spec=discord.Member)
        member.id = 2002
        member.roles = []
        member.add_roles = AsyncMock()

        interaction = MagicMock(spec=discord.Interaction)
        interaction.client = self.bot
        interaction.guild = guild
        interaction.user = member
        interaction.response.send_message = AsyncMock()

        orig_get_role = discord.Guild.get_role

        def fake_get_role(g_self: discord.Guild, rid: int) -> discord.Role | None:
            if rid == member_role.id:
                return member_role
            return orig_get_role(g_self, rid)

        with patch.object(discord.Guild, "get_role", fake_get_role):
            button = VerifyGateButton(guild.id)
            await button.callback(interaction)

        member.add_roles.assert_awaited_once_with(
            member_role,
            reason="Moonys BOT • Hoàn tất xác minh cổng thành viên (Nút bấm)",
        )
        interaction.response.send_message.assert_awaited_once()
        call_args = interaction.response.send_message.call_args
        self.assertTrue(call_args.kwargs.get("ephemeral"))
        self.assertIn("Xác minh thành công", call_args.args[0])

    async def test_persistent_verify_gate_button_quarantine_blocked(self) -> None:
        guild = self.guild
        member_role = self._create_mock_role(1001, "Member", position=5)
        quarantine_role = self._create_mock_role(9999, "Quarantined", position=1)

        await self.bot.db.configure(
            guild.id,
            verify_initialized=True,
            verify_member_role_id=member_role.id,
            quarantine_role=quarantine_role.id,
        )

        member = MagicMock(spec=discord.Member)
        member.id = 2003
        member.roles = [quarantine_role]
        member.add_roles = AsyncMock()

        interaction = MagicMock(spec=discord.Interaction)
        interaction.client = self.bot
        interaction.guild = guild
        interaction.user = member
        interaction.response.send_message = AsyncMock()

        orig_get_role = discord.Guild.get_role

        def fake_get_role(g_self: discord.Guild, rid: int) -> discord.Role | None:
            if rid == member_role.id:
                return member_role
            return orig_get_role(g_self, rid)

        with patch.object(discord.Guild, "get_role", fake_get_role):
            button = VerifyGateButton(guild.id)
            await button.callback(interaction)

        member.add_roles.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        call_args = interaction.response.send_message.call_args
        self.assertIn("cách ly", call_args.args[0])

    async def test_persistent_verify_gate_button_captcha_mode_and_modal(self) -> None:
        guild = self.guild
        member_role = self._create_mock_role(1001, "Member", position=5)

        await self.bot.db.configure(
            guild.id,
            verify_initialized=True,
            verify_member_role_id=member_role.id,
            verify_mode="captcha",
        )

        member = MagicMock(spec=discord.Member)
        member.id = 2004
        member.roles = []
        member.add_roles = AsyncMock()

        interaction = MagicMock(spec=discord.Interaction)
        interaction.client = self.bot
        interaction.guild = guild
        interaction.user = member
        interaction.response.send_modal = AsyncMock()
        interaction.response.send_message = AsyncMock()

        orig_get_role = discord.Guild.get_role

        def fake_get_role(g_self: discord.Guild, rid: int) -> discord.Role | None:
            if rid == member_role.id:
                return member_role
            return orig_get_role(g_self, rid)

        with patch.object(discord.Guild, "get_role", fake_get_role):
            button = VerifyGateButton(guild.id)
            await button.callback(interaction)

        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.call_args.args[0]
        self.assertIsInstance(modal, CaptchaVerifyModal)
        expected_code = modal.expected_code

        # Test modal submit: Wrong code
        wrong_inter = MagicMock(spec=discord.Interaction)
        wrong_inter.response.send_message = AsyncMock()
        modal.captcha_input._value = "WRONG1"
        await modal.on_submit(wrong_inter)
        member.add_roles.assert_not_awaited()
        self.assertIn("không chính xác", wrong_inter.response.send_message.call_args.args[0])

        # Test modal submit: Correct code
        correct_inter = MagicMock(spec=discord.Interaction)
        correct_inter.response.send_message = AsyncMock()
        modal.captcha_input._value = expected_code.lower()
        await modal.on_submit(correct_inter)
        member.add_roles.assert_awaited_once_with(
            member_role,
            reason="Moonys BOT • Hoàn tất xác minh cổng thành viên (Captcha)",
        )
        self.assertIn("thành công", correct_inter.response.send_message.call_args.args[0])

    async def test_event_coordination_greeter_skips_verify_role(self) -> None:
        guild = self.guild
        greeter_cog = Greeter(self.bot)
        auto_role_1 = 5001
        verify_role_id = 5002

        await self.bot.db.configure(
            guild.id,
            verify_initialized=True,
            verify_member_role_id=verify_role_id,
            greeter={"auto_role_ids": [auto_role_1, verify_role_id]},
        )

        member = MagicMock(spec=discord.Member)
        member.guild = guild
        member.bot = False
        member.id = 3001

        with patch.object(greeter_cog, "_assign_auto_roles", new=AsyncMock()) as mock_assign:
            await greeter_cog.on_member_join(member)
            mock_assign.assert_awaited_once_with(member, [auto_role_1])

    async def test_verify_start_listeners(self) -> None:
        guild = self.guild
        verify_cog = self.bot.get_cog("VerifyStart")
        self.assertIsNotNone(verify_cog)
        assert verify_cog is not None
        member_role = self._create_mock_role(6001, "Member", position=5)

        await self.bot.db.configure(
            guild.id,
            verify_initialized=True,
            verify_lock_new_channels=True,
            verify_member_role_id=member_role.id,
            verify_message_id=777888999,
        )

        # 1. on_guild_channel_create
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 999001
        channel.guild = guild
        channel.overwrites_for.return_value = discord.PermissionOverwrite()
        channel.set_permissions = AsyncMock()

        orig_get_role = discord.Guild.get_role

        def fake_get_role(g_self: discord.Guild, rid: int) -> discord.Role | None:
            if rid == member_role.id:
                return member_role
            return orig_get_role(g_self, rid)

        with patch.object(discord.Guild, "get_role", fake_get_role):
            await verify_cog.on_guild_channel_create(channel)
        self.assertEqual(channel.set_permissions.await_count, 2)

        # 2. on_raw_message_delete clears verify_message_id
        payload = MagicMock(spec=discord.RawMessageDeleteEvent)
        payload.guild_id = guild.id
        payload.message_id = 777888999

        await verify_cog.on_raw_message_delete(payload)
        cfg_after = await self.bot.db.config(guild.id)
        self.assertIsNone(cfg_after.verify_message_id)

    async def test_start_command_flow_and_onboarding_error(self) -> None:
        guild = self.guild
        verify_cog = self.bot.get_cog("VerifyStart")
        self.assertIsNotNone(verify_cog)
        assert verify_cog is not None
        member_role = self._create_mock_role(8001, "Official Member", position=5)

        # 1. Reject if already initialized
        await self.bot.db.configure(guild.id, verify_initialized=True)
        ctx = MagicMock()
        ctx.bot = self.bot
        ctx.guild = guild
        ctx.author = MagicMock(id=99)
        with patch("bot.cogs.verify_start.respond", new=AsyncMock()) as mock_respond:
            await verify_cog.start.callback(verify_cog, ctx)
            mock_respond.assert_awaited_once()
            self.assertEqual(mock_respond.call_args.args[2], t("vi", "verify.already_initialized"))

        # 2. Render setup view when not initialized
        await self.bot.db.configure(guild.id, verify_initialized=False)
        with patch("bot.ui.v2_factory.ComponentV2Factory.send_v2", new=AsyncMock()) as mock_send_v2:
            await verify_cog.start.callback(verify_cog, ctx)
            mock_send_v2.assert_awaited_once()
            view = mock_send_v2.call_args.args[1]
            self.assertFalse(view.strip_old_roles)
            self.assertEqual(view.mode, "button")

            # Test toggles
            inter = MagicMock(spec=discord.Interaction)
            inter.response.is_done.return_value = False
            inter.response.edit_message = AsyncMock()

            await view.on_toggle_mode(inter)
            self.assertEqual(view.mode, "captcha")

            await view.on_toggle_strip(inter)
            self.assertTrue(view.strip_old_roles)

            await view.on_toggle_lock(inter)
            self.assertFalse(view.lock_new_channels)

            # Test role select
            view.selected_role = member_role

            # 3. Execution safety: Onboarding 350003 + channel lock + role strip
            normal_channel = MagicMock(spec=discord.TextChannel)
            normal_channel.id = 111001
            normal_channel.position = 1
            normal_channel.type = discord.ChannelType.text
            normal_channel.overwrites_for.return_value = discord.PermissionOverwrite()
            normal_channel.set_permissions = AsyncMock()

            onboarding_channel = MagicMock(spec=discord.TextChannel)
            onboarding_channel.id = 111002
            onboarding_channel.position = 2
            onboarding_channel.type = discord.ChannelType.text
            onboarding_channel.overwrites_for.return_value = discord.PermissionOverwrite()
            http_err = discord.HTTPException(MagicMock(status=400), "Onboarding")
            http_err.code = 350003
            onboarding_channel.set_permissions = AsyncMock(side_effect=http_err)

            verify_text_chan = MagicMock(spec=discord.TextChannel)
            verify_text_chan.id = 111003
            verify_text_chan.position = 3
            verify_text_chan.type = discord.ChannelType.text
            verify_text_chan.name = "xác-minh-thành-viên"
            verify_text_chan.pin = AsyncMock()

            # Normal member with role (to be stripped)
            victim = MagicMock(spec=discord.Member)
            victim.id = 4001
            victim.bot = False
            victim.guild_permissions = discord.Permissions.none()
            victim.top_role = self._create_mock_role(1, "LowRole", position=1)
            victim.roles = [member_role]
            victim.remove_roles = AsyncMock()

            # Exempt owner (must NOT be stripped)
            exempt_owner = MagicMock(spec=discord.Member)
            exempt_owner.id = guild.owner_id
            exempt_owner.bot = False
            exempt_owner.roles = [member_role]
            exempt_owner.remove_roles = AsyncMock()

            guild._channels.clear()
            guild._channels[normal_channel.id] = normal_channel
            guild._channels[onboarding_channel.id] = onboarding_channel
            guild._channels[verify_text_chan.id] = verify_text_chan

            guild._members.clear()
            guild._members[victim.id] = victim
            guild._members[exempt_owner.id] = exempt_owner

            confirm_inter = MagicMock(spec=discord.Interaction)
            confirm_inter.guild = guild
            confirm_inter.response.is_done.return_value = True
            confirm_inter.edit_original_response = AsyncMock()

            with (
                patch("bot.ui.v2_factory.ComponentV2Factory.send_v2", new=AsyncMock(return_value=MagicMock(id=999888, pin=AsyncMock()))),
                patch("asyncio.sleep", new=AsyncMock()),
            ):
                await verify_cog._handle_start_confirm(confirm_inter, view)

            # Assertions: channel locks and role strip
            normal_channel.set_permissions.assert_awaited()
            victim.remove_roles.assert_awaited_once_with(
                member_role,
                reason="Moonys BOT • Gỡ role Member cũ để yêu cầu xác minh qua cổng",
            )
            exempt_owner.remove_roles.assert_not_awaited()

            # Assertions: final edit uses LayoutView, NO content=
            confirm_inter.edit_original_response.assert_awaited_once()
            edit_kwargs = confirm_inter.edit_original_response.call_args.kwargs
            self.assertNotIn("content", edit_kwargs)
            self.assertIsInstance(edit_kwargs["view"], discord.ui.LayoutView)

            cfg_saved = await self.bot.db.config(guild.id)
            self.assertTrue(cfg_saved.verify_initialized)
            self.assertEqual(cfg_saved.verify_member_role_id, member_role.id)
            self.assertEqual(cfg_saved.verify_channel_id, verify_text_chan.id)
            self.assertEqual(cfg_saved.verify_message_id, 999888)
            self.assertEqual(cfg_saved.verify_mode, "captcha")
            self.assertFalse(cfg_saved.verify_lock_new_channels)

    async def test_security_whitelist_command_flow(self) -> None:
        guild = self.guild
        verify_cog = self.bot.get_cog("VerifyStart")
        self.assertIsNotNone(verify_cog)
        assert verify_cog is not None
        member_role = self._create_mock_role(8002, "Member", position=5)
        guild._roles[member_role.id] = member_role

        # 1. Reject when not initialized
        await self.bot.db.configure(guild.id, verify_initialized=False)
        ctx = MagicMock()
        ctx.bot = self.bot
        ctx.guild = guild
        ctx.author = MagicMock(id=99)
        with patch("bot.cogs.verify_start.respond", new=AsyncMock()) as mock_respond:
            await verify_cog.security_whitelist.callback(verify_cog, ctx)
            mock_respond.assert_awaited_once()
            self.assertEqual(mock_respond.call_args.args[2], t("vi", "verify.not_initialized"))

        # 2. Render SecurityWhitelistView when initialized
        await self.bot.db.configure(
            guild.id,
            verify_initialized=True,
            verify_member_role_id=member_role.id,
            verify_channel_id=111003,
            verify_mode="button",
            verify_exempt_channel_ids=[100, 200],
        )

        with patch("bot.ui.v2_factory.ComponentV2Factory.send_v2", new=AsyncMock()) as mock_send_v2:
            await verify_cog.security_whitelist.callback(verify_cog, ctx)
            mock_send_v2.assert_awaited_once()
            wl_view = mock_send_v2.call_args.args[1]
            self.assertEqual(wl_view.exempt_channel_ids, [100, 200])

            # Test updating channel whitelist
            inter = MagicMock(spec=discord.Interaction)
            inter.response.is_done.return_value = False
            inter.response.edit_message = AsyncMock()

            await wl_view.handle_update_channels(inter, [100, 200, 300])
            cfg_updated = await self.bot.db.config(guild.id)
            self.assertEqual(cfg_updated.verify_exempt_channel_ids, [100, 200, 300])

            # Test repost verify card
            repost_inter = MagicMock(spec=discord.Interaction)
            repost_inter.guild = guild
            repost_inter.response.is_done.return_value = True
            repost_inter.followup.send = AsyncMock()
            target_chan = MagicMock(spec=discord.TextChannel, id=111003, name="xác-minh")
            guild._channels[111003] = target_chan

            with patch("bot.ui.v2_factory.ComponentV2Factory.send_v2", new=AsyncMock(return_value=MagicMock(id=555666, pin=AsyncMock()))):
                await verify_cog._handle_whitelist_repost(repost_inter)
            cfg_after_repost = await self.bot.db.config(guild.id)
            self.assertEqual(cfg_after_repost.verify_message_id, 555666)

            # Test sync channels
            sync_inter = MagicMock(spec=discord.Interaction)
            sync_inter.guild = guild
            sync_inter.response.is_done.return_value = True
            sync_inter.followup.send = AsyncMock()
            public_chan = MagicMock(spec=discord.TextChannel)
            public_chan.id = 9991
            public_chan.overwrites_for.return_value = discord.PermissionOverwrite()
            public_chan.set_permissions = AsyncMock()
            exempt_chan = MagicMock(spec=discord.TextChannel)
            exempt_chan.id = 100
            exempt_chan.set_permissions = AsyncMock()
            guild._channels.clear()
            guild._channels[public_chan.id] = public_chan
            guild._channels[exempt_chan.id] = exempt_chan

            with patch("asyncio.sleep", new=AsyncMock()):
                await verify_cog._handle_whitelist_sync(sync_inter)
            public_chan.set_permissions.assert_awaited()
            exempt_chan.set_permissions.assert_not_awaited()

            # Test reset gate
            reset_inter = MagicMock(spec=discord.Interaction)
            reset_inter.guild = guild
            reset_inter.response.is_done.return_value = True
            reset_inter.edit_original_response = AsyncMock()

            await verify_cog._handle_whitelist_reset(reset_inter)
            reset_inter.edit_original_response.assert_awaited_once()
            reset_kwargs = reset_inter.edit_original_response.call_args.kwargs
            self.assertNotIn("content", reset_kwargs)
            self.assertIsInstance(reset_kwargs["view"], discord.ui.LayoutView)
            cfg_after_reset = await self.bot.db.config(guild.id)
            self.assertFalse(cfg_after_reset.verify_initialized)
            self.assertIsNone(cfg_after_reset.verify_message_id)

    def test_build_static_v2_notice_returns_layout_view(self) -> None:
        """``build_static_v2_notice`` returns a non-interactive ``LayoutView``."""
        notice = build_static_v2_notice("Thông báo mẫu")
        self.assertIsInstance(notice, discord.ui.LayoutView)
        texts = [
            item.content
            for item in notice.walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        ]
        self.assertTrue(any("Thông báo mẫu" in txt for txt in texts))

    async def test_on_cancel_click_uses_layout_view(self) -> None:
        """``on_cancel_click`` edits with ``view=LayoutView`` and NO ``content=``."""
        from bot.ui.verify_start_v2 import VerifyStartSetupView

        guild = self.guild
        view = VerifyStartSetupView(
            self.bot, 99, guild, lang="vi", timeout=300.0
        )

        inter = MagicMock(spec=discord.Interaction)
        inter.response.is_done.return_value = False
        inter.response.edit_message = AsyncMock()

        await view.on_cancel_click(inter)

        inter.response.edit_message.assert_awaited_once()
        kwargs = inter.response.edit_message.call_args.kwargs
        self.assertNotIn("content", kwargs)
        self.assertIsInstance(kwargs["view"], discord.ui.LayoutView)

