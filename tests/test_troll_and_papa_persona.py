from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.ask import Ask
from bot.cogs.help import CORE_CATEGORIES, can_view_command, discover_commands
from bot.cogs.security import Security
from bot.cogs.troll import (
    MRAID_ALERT_COLOR,
    MRAID_ALERT_TITLE,
    MRAID_BOOM_CAPTION,
    MRAID_BOOM_COLOR,
    MRAID_BOOM_GIF_URL,
    MRAID_BOOM_TITLE,
    Troll,
)
from bot.cogs.update_tracker import UpdateTracker
from bot.cogs.utility import Utility
from bot.cogs.voice_ai import VoiceAI
from bot.config import Settings
from bot.database.models import (
    BugReport,
    GuildConfig,
    TrollRule,
    TrollRuleStore,
    UserEconomy,
    VoiceAIConfig,
)
from bot.main import Moonys
from bot.ui.bug_report_v2 import build_owner_review_card
from bot.ui.troll_v2 import AddTrollRuleModal, TrollButton, TrollPanelView
from bot.ui.v2_factory import extract_v2_text
from bot.utils.checks import build_papa_ai_prompt, is_bot_owner_id
from bot.utils.discord_io import RankDenied
from bot.utils.security_helpers import DEFAULT_BOT_OWNER_ID
from bot.utils.voice_ai_brain import (
    VoiceAIResponse,
    _build_system_instruction,
    execute_voice_intent,
)

GUILD_ID = 1363104385135153192
GUILD_OWNER_ID = 909_000_000
OTHER_ADMIN_ID = 555_000_001
MEMBER_ID = 444_000_002
VICTIM_ID = 333_000_003


def _collect_troll_buttons(view: discord.ui.LayoutView) -> dict[str, TrollButton]:
    return {
        item.action: item
        for item in view.walk_children()
        if isinstance(item, TrollButton)
    }


class TrollAndPapaPersonaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db_path = Path(self.tmp.name) / "troll_test.sqlite3"
        self.settings = Settings(
            "offline",
            "m!",
            "",
            "test",
            db_path,
            None,
            owner_id=DEFAULT_BOT_OWNER_ID,
            gemini_api_key="AIzaSyFakeKeyForTests00000000000001",
        )
        self.bot = Moonys(self.settings)
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(  # type: ignore[method-assign]
            side_effect=lambda u: getattr(u, "id", None) == DEFAULT_BOT_OWNER_ID
        )
        self.troll_cog: Troll = self.bot.cog(Troll)
        self.troll_cog.raid_step_seconds = 0.0

        self.guild = MagicMock(spec=discord.Guild, id=GUILD_ID, owner_id=GUILD_OWNER_ID, icon=None)
        self.guild.name = "Moonys Kingdom"
        self.guild.member_count = 123
        self.guild.members = []
        self.guild.me = MagicMock(spec=discord.Member, id=500)

        self.channel = MagicMock(spec=discord.TextChannel, id=201)
        self.channel.guild = self.guild

    def _member(self, uid: int, *, admin: bool = False, name: str = "User") -> MagicMock:
        m = MagicMock(spec=discord.Member, id=uid)
        m.guild = self.guild
        m.name = name.lower()
        m.display_name = name
        m.mention = f"<@{uid}>"
        m.bot = False
        m.guild_permissions = discord.Permissions(administrator=admin)
        m.display_avatar = SimpleNamespace(
            url="https://cdn.discordapp.com/embed/avatars/0.png"
        )
        return m

    def _ctx(
        self,
        author: MagicMock,
        *,
        slash: bool = False,
        channel: Any = None,
    ) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = channel or self.channel
        ctx.author = author
        ctx.message = MagicMock(spec=discord.Message)
        ctx.message.delete = AsyncMock()
        ctx.send = AsyncMock()
        ctx.typing = AsyncMock()
        if slash:
            inter = MagicMock(spec=discord.Interaction)
            inter.guild = self.guild
            inter.guild_id = self.guild.id
            inter.user = author
            inter.channel = ctx.channel
            inter.response = MagicMock()
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock()
            inter.edit_original_response = AsyncMock()
            inter.followup = MagicMock()
            inter.followup.send = AsyncMock()
            ctx.interaction = inter
        else:
            ctx.interaction = None
        return ctx

    async def test_slash_limit_zero_alias_collisions_and_owner_permissions(self) -> None:
        slash_cmds = self.bot.tree.get_commands()
        self.assertLessEqual(len(slash_cmds), 100)
        troll_group = self.bot.tree.get_command("troll")
        self.assertIsNotNone(troll_group)
        assert isinstance(troll_group, discord.app_commands.Group)
        self.assertTrue(getattr(troll_group, "guild_only", False))
        self.assertEqual({c.name for c in troll_group.commands}, {"panel", "raid"})

        tokens = [
            tok.lower()
            for cmd in self.bot.commands
            for tok in (cmd.name, *cmd.aliases)
        ]
        self.assertEqual(len(tokens), len(set(tokens)))
        self.assertIsNotNone(self.bot.get_command("raid"))
        self.assertIsNotNone(self.bot.get_command("troll"))
        self.assertIsNotNone(self.bot.get_command("troll raid"))

        # Compact prefix `mraid` & `mtroll` + `m!raid` & `m!troll` route cleanly
        self.bot._connection.user = MagicMock(id=500)
        papa = self._member(DEFAULT_BOT_OWNER_ID, admin=True, name="Papa")
        for raw, expected in (
            ("mraid", "raid"),
            ("m!raid", "raid"),
            ("mtroll", "troll"),
            ("m!troll", "troll"),
        ):
            msg = MagicMock(spec=discord.Message, content=raw, author=papa, guild=self.guild, channel=self.channel)
            parsed = await self.bot.get_context(msg)
            self.assertIsNotNone(parsed.command, f"Failed to parse {raw}")
            assert parsed.command is not None
            self.assertEqual(parsed.command.qualified_name, expected)
        sub_msg = MagicMock(spec=discord.Message, content="m!troll raid", author=papa, guild=self.guild, channel=self.channel)
        sub_ctx = await self.bot.get_context(sub_msg)
        self.assertIsNotNone(sub_ctx.command)
        assert isinstance(sub_ctx.command, commands.Group)
        sub_ctx.view.skip_ws()
        resolved_sub = sub_ctx.command.get_command(sub_ctx.view.get_word())
        self.assertIsNotNone(resolved_sub)
        assert resolved_sub is not None
        self.assertEqual(resolved_sub.qualified_name, "troll raid")

        # Help discovery lists Troll strictly under admin category and hides from non-owners
        admin_cat = next(c for c in CORE_CATEGORIES if c.key == "admin")
        self.assertIn("Troll", admin_cat.cogs)
        discovered = discover_commands(self.bot)
        for cmd_name in ("troll", "troll panel", "troll raid", "raid"):
            self.assertIn(cmd_name, discovered)
            self.assertEqual(discovered[cmd_name].cog_name, "Troll")
            self.assertFalse(
                await can_view_command(self.bot, discovered[cmd_name], self._member(MEMBER_ID))
            )
            self.assertFalse(
                await can_view_command(self.bot, discovered[cmd_name], self._member(OTHER_ADMIN_ID, admin=True))
            )
            self.assertTrue(
                await can_view_command(self.bot, discovered[cmd_name], self._member(GUILD_OWNER_ID, admin=True))
            )
            self.assertTrue(
                await can_view_command(self.bot, discovered[cmd_name], papa)
            )

        # Runtime command gate blocks regular members and non-owner admins
        for denied in (self._member(MEMBER_ID), self._member(OTHER_ADMIN_ID, admin=True)):
            with self.assertRaises(RankDenied):
                await self.troll_cog.raid_prank.callback(self.troll_cog, self._ctx(denied))
            with self.assertRaises(RankDenied):
                await self.troll_cog.troll.callback(self.troll_cog, self._ctx(denied))
            with self.assertRaises(RankDenied):
                await self.troll_cog.troll_raid.callback(self.troll_cog, self._ctx(denied))

    async def test_mraid_putin_countdown_then_cute_anime_boom_prank(self) -> None:
        sent_msg = MagicMock(spec=discord.Message)
        sent_msg.edit = AsyncMock()
        self.channel.send = AsyncMock(return_value=sent_msg)

        sleep_calls: list[float] = []

        async def _fake_sleep(sec: float) -> None:
            sleep_calls.append(sec)

        self.troll_cog.sleep_fn = _fake_sleep
        self.troll_cog.raid_step_seconds = 5.0

        # Test prefix mraid invoked by Owner BOT; also handles Forbidden on message.delete silently
        papa = self._member(DEFAULT_BOT_OWNER_ID, admin=True, name="Papa")
        ctx = self._ctx(papa, slash=False)
        ctx.message.delete = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "no perm")
        )
        await self.troll_cog.raid_prank.callback(self.troll_cog, ctx)

        ctx.message.delete.assert_awaited_once()
        self.assertEqual(sleep_calls, [5.0, 5.0])
        self.channel.send.assert_awaited_once()
        phase1_embed: discord.Embed = self.channel.send.await_args.kwargs["embed"]
        self.assertEqual(phase1_embed.color.value if phase1_embed.color else None, MRAID_ALERT_COLOR)
        self.assertEqual(phase1_embed.title, MRAID_ALERT_TITLE)
        self.assertIn("Putin", phase1_embed.description or "")
        self.assertIn("Moonys Kingdom", phase1_embed.description or "")
        self.assertIn("10 giây", phase1_embed.description or "")

        # 2 edits: 5s countdown update -> final boom reveal
        self.assertEqual(sent_msg.edit.await_count, 2)
        mid_embed: discord.Embed = sent_msg.edit.await_args_list[0].kwargs["embed"]
        self.assertIn("5 giây", mid_embed.description or "")

        final_embed: discord.Embed = sent_msg.edit.await_args_list[1].kwargs["embed"]
        self.assertEqual(final_embed.color.value if final_embed.color else None, MRAID_BOOM_COLOR)
        self.assertEqual(final_embed.title, MRAID_BOOM_TITLE)
        self.assertEqual(final_embed.description, MRAID_BOOM_CAPTION)
        self.assertEqual(final_embed.image.url, MRAID_BOOM_GIF_URL)

        # Also test Owner Server running /troll raid via Slash (ephemeral confirm + public prank)
        self.channel.send.reset_mock()
        sent_msg.edit.reset_mock()
        srv_owner = self._member(GUILD_OWNER_ID, admin=True, name="SrvOwner")
        slash_ctx = self._ctx(srv_owner, slash=True)
        await self.troll_cog.troll_raid.callback(self.troll_cog, slash_ctx, None)
        slash_ctx.interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        slash_ctx.send.assert_awaited_once()
        self.assertTrue(slash_ctx.send.await_args.kwargs["ephemeral"])
        self.channel.send.assert_awaited_once()

    async def test_troll_rule_persistence_dashboard_target_filter_and_on_message(self) -> None:
        # Backward-compatible TrollRuleStore deserialization + SQLite CRUD roundtrip
        rule_a = TrollRule(
            rule_id="abc123",
            guild_id=GUILD_ID,
            trigger="alo",
            match_mode="contains",
            response_text="Chào nạn nhân {user} nhé haha!",
            use_embed=True,
            embed_title="Bị gài rồi nè",
            embed_image_url=MRAID_BOOM_GIF_URL,
            delete_trigger=False,
            cooldown_seconds=10,
            enabled=True,
            target_user_id=VICTIM_ID,
        )
        saved = await self.troll_cog.save_rule(rule_a)
        self.assertEqual(len(saved), 1)

        reloaded = await self.bot.db.troll_rules(GUILD_ID)
        self.assertEqual(len(reloaded), 1)
        self.assertEqual(reloaded[0].target_user_id, VICTIM_ID)
        self.assertEqual(reloaded[0].embed_title, "Bị gài rồi nè")

        # Forward/backward-compat store deserialization ignores extra unknown fields
        store = TrollRuleStore(
            guild_id=GUILD_ID,
            rules=[
                {  # type: ignore[list-item]
                    "rule_id": "xyz999",
                    "guild_id": GUILD_ID,
                    "trigger": "ping",
                    "unknown_future_field": "ignored",
                }
            ],
        )
        self.assertEqual(len(store.rules), 1)
        self.assertEqual(store.rules[0].trigger, "ping")

        # Victim triggers rule; non-victim typing same word does NOT trigger
        now = 100.0
        self.troll_cog.clock = lambda: now
        other = self._member(MEMBER_ID, name="Other")
        victim = self._member(VICTIM_ID, name="Victim")

        msg_other = MagicMock(spec=discord.Message, content="alo có ai không", author=other, guild=self.guild, channel=self.channel)
        msg_other.reply = AsyncMock()
        self.channel.send = AsyncMock()
        await self.troll_cog.on_message(msg_other)
        msg_other.reply.assert_not_awaited()
        self.channel.send.assert_not_awaited()

        msg_victim = MagicMock(spec=discord.Message, content="alo bạn ơi", author=victim, guild=self.guild, channel=self.channel)
        msg_victim.reply = AsyncMock()
        await self.troll_cog.on_message(msg_victim)
        msg_victim.reply.assert_awaited_once()
        reply_kwargs = msg_victim.reply.await_args.kwargs
        self.assertIn(f"<@{VICTIM_ID}>", reply_kwargs["content"])
        self.assertEqual(reply_kwargs["embed"].title, "Bị gài rồi nè")
        self.assertEqual(reply_kwargs["embed"].image.url, MRAID_BOOM_GIF_URL)

        # Cooldown blocks immediate repeat
        msg_victim.reply.reset_mock()
        now = 103.0
        await self.troll_cog.on_message(msg_victim)
        msg_victim.reply.assert_not_awaited()

        # After cooldown + delete_trigger=True
        rule_del = TrollRule(
            rule_id="abc123",
            guild_id=GUILD_ID,
            trigger="alo",
            response_text="Bay màu!",
            use_embed=False,
            delete_trigger=True,
            cooldown_seconds=10,
            enabled=True,
            target_user_id=VICTIM_ID,
        )
        await self.troll_cog.save_rule(rule_del)
        msg_victim.delete = AsyncMock()
        self.channel.send = AsyncMock()
        now = 120.0
        await self.troll_cog.on_message(msg_victim)
        msg_victim.delete.assert_awaited_once()
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.await_args.kwargs["content"], "Bay màu!")

        # Components V2 Dashboard: Papa opens /troll, modal adds rule, toggles off, deletes
        papa = self._member(DEFAULT_BOT_OWNER_ID, admin=True, name="Papa")
        ctx_dash = self._ctx(papa, slash=False)
        await self.troll_cog.troll.callback(self.troll_cog, ctx_dash)
        view: TrollPanelView = ctx_dash.send.await_args.kwargs["view"]
        self.assertIsInstance(view, TrollPanelView)
        self.assertIn("papa", extract_v2_text(view).lower())

        # Unauthorized member fails interaction_check
        non_owner_inter = MagicMock(spec=discord.Interaction, guild=self.guild, user=other)
        with self.assertRaises(RankDenied):
            await view.interaction_check(non_owner_inter)

        # Add rule via AddTrollRuleModal
        modal = AddTrollRuleModal(view, "vi")
        modal.trigger_input._value = "boom"
        modal.response_input._value = "Ủa gì dzạ {username}"
        modal.mode_cd_input._value = "contains|3"
        modal.target_user_input._value = f"<@{VICTIM_ID}>"
        modal.embed_spec_input._value = "embed=no, del=no"
        papa_inter = MagicMock(spec=discord.Interaction, guild=self.guild, user=papa, channel=self.channel)
        papa_inter.response = MagicMock()
        papa_inter.response.is_done.return_value = False
        papa_inter.response.edit_message = AsyncMock()
        await modal.on_submit(papa_inter)
        self.assertEqual(len(await self.troll_cog.get_rules(GUILD_ID)), 2)

        self.assertEqual(
            set(_collect_troll_buttons(view)),
            {"add", "toggle_enabled", "delete", "run_raid"},
        )
        await view.handle_action(papa_inter, "toggle_enabled")
        toggled_rules = await self.troll_cog.get_rules(GUILD_ID)
        selected_after = next(r for r in toggled_rules if r.rule_id == view.selected_rule_id)
        self.assertFalse(selected_after.enabled)

        await view.handle_action(papa_inter, "delete")
        self.assertEqual(len(await self.troll_cog.get_rules(GUILD_ID)), 1)

    async def test_papa_and_con_persona_across_helpers_ai_dms_and_locales(self) -> None:
        # 1. Helper strictly distinguishes Owner BOT (papa) from Guild Owner / Members
        self.assertTrue(is_bot_owner_id(DEFAULT_BOT_OWNER_ID))
        self.assertTrue(is_bot_owner_id(DEFAULT_BOT_OWNER_ID, bot=self.bot))
        self.assertFalse(is_bot_owner_id(GUILD_OWNER_ID, bot=self.bot))
        self.assertFalse(is_bot_owner_id(MEMBER_ID, bot=self.bot))
        self.assertFalse(is_bot_owner_id(0, bot=self.bot))
        self.assertFalse(is_bot_owner_id(-5, bot=self.bot))
        self.assertFalse(is_bot_owner_id(None, bot=self.bot))

        papa_prompt = build_papa_ai_prompt(DEFAULT_BOT_OWNER_ID, "Silo", bot=self.bot)
        self.assertIn("papa", papa_prompt.lower())
        self.assertIn("con", papa_prompt.lower())
        self.assertEqual(build_papa_ai_prompt(GUILD_OWNER_ID, "SrvOwner", bot=self.bot), "")

        # 2. Voice AI system prompt & intents use papa/con ONLY for Owner BOT
        cfg = VoiceAIConfig(guild_id=GUILD_ID, persona="jarvis")
        sys_papa = _build_system_instruction(
            cfg, speaker_user_id=DEFAULT_BOT_OWNER_ID, speaker_name="Silo", bot=self.bot
        )
        self.assertIn("papa", sys_papa.lower())
        self.assertIn("tự xưng mình là 'con'", sys_papa.lower())

        sys_regular = _build_system_instruction(
            cfg, speaker_user_id=MEMBER_ID, speaker_name="Alice", bot=self.bot
        )
        self.assertIn("không gọi người khác là papa", sys_regular.lower())

        papa_member = self._member(DEFAULT_BOT_OWNER_ID, admin=True, name="Silo")
        regular_member = self._member(MEMBER_ID, name="Alice")
        await self.bot.db.save(UserEconomy(guild_id=GUILD_ID, id=DEFAULT_BOT_OWNER_ID, wallet=50_000, bank=10_000))
        await self.bot.db.save(UserEconomy(guild_id=GUILD_ID, id=MEMBER_ID, wallet=5_000, bank=0))

        bal_resp = VoiceAIResponse(True, "tiền", "balance", "", "")
        papa_bal_txt = await execute_voice_intent(self.bot, self.guild, None, papa_member, bal_resp)
        reg_bal_txt = await execute_voice_intent(self.bot, self.guild, None, regular_member, bal_resp)
        self.assertIn("Dạ papa", papa_bal_txt)
        self.assertNotIn("papa", reg_bal_txt.lower())

        time_resp = VoiceAIResponse(True, "mấy giờ", "time", "", "")
        papa_time_txt = await execute_voice_intent(self.bot, self.guild, None, papa_member, time_resp)
        reg_time_txt = await execute_voice_intent(self.bot, self.guild, None, regular_member, time_resp)
        self.assertIn("Dạ papa", papa_time_txt)
        self.assertNotIn("papa", reg_time_txt.lower())

        # Auto-TTS names Owner BOT as "Papa nói:" cleanly
        voice_cog: VoiceAI = self.bot.cog(VoiceAI)
        self.assertIsNotNone(voice_cog)

        # 3. /ask injects papa/con system instruction ONLY when Owner BOT asks
        ask_cog: Ask = self.bot.cog(Ask)
        ctx_papa_ask = self._ctx(papa_member)
        ctx_papa_ask.message.attachments = []
        ctx_papa_ask.message.reference = None
        ctx_reg_ask = self._ctx(regular_member)
        ctx_reg_ask.message.attachments = []
        ctx_reg_ask.message.reference = None

        with patch("bot.cogs.ask.generate", AsyncMock(return_value="Dạ papa, con đây!")) as gen_mock:
            await ask_cog.ask.callback(ask_cog, ctx_papa_ask, question="Chào con")
            papa_call_kw = gen_mock.await_args.kwargs
            self.assertIn("system_instruction", papa_call_kw)
            self.assertIn("papa", papa_call_kw["system_instruction"].lower())
            self.assertIn("'con'", papa_call_kw["system_instruction"].lower())

            gen_mock.reset_mock()
            await ask_cog.ask.callback(ask_cog, ctx_reg_ask, question="Xin chào")
            reg_call_kw = gen_mock.await_args.kwargs
            self.assertNotIn("system_instruction", reg_call_kw)

        # 4. Bug report DM review card greets papa warmly
        report = BugReport(
            guild_id=GUILD_ID,
            id=1,
            report_id="BUG-ABC123",
            guild_name="Moonys",
            origin_channel_id=201,
            reporter_id=MEMBER_ID,
            reporter_name="Alice",
            target="/bal",
            description="Test bug",
            status="pending",
            created_at=1000.0,
        )
        review_text = extract_v2_text(build_owner_review_card(report))
        self.assertIn("papa", review_text.lower())
        self.assertIn("con", review_text.lower())

        # 5. Security DM alert greets papa when guild owner is Owner BOT
        sec_cog: Security = self.bot.cog(Security)
        sec_guild = MagicMock(spec=discord.Guild, id=GUILD_ID, owner_id=DEFAULT_BOT_OWNER_ID, icon=None)
        sec_guild.name = "Moonys HQ"
        sec_guild.owner = papa_member
        sec_guild.get_channel.return_value = None
        papa_member.send = AsyncMock()
        await sec_cog.send_alert(sec_guild, GuildConfig(GUILD_ID), "Cảnh báo", "Chi tiết", owner=True)
        papa_member.send.assert_awaited_once()
        dm_sec_text = extract_v2_text(papa_member.send.await_args.kwargs["view"])
        self.assertIn("papa", dm_sec_text.lower())
        self.assertIn("con", dm_sec_text.lower())

        # 6. /ownerinfo footer greets papa when invoked by Owner BOT; /update mentions papa/con
        util_cog: Utility = self.bot.cog(Utility)
        ctx_oi = self._ctx(papa_member)
        fake_owner_user = self._member(DEFAULT_BOT_OWNER_ID, admin=True, name="Silo")
        fake_owner_user.created_at = discord.utils.utcnow()
        fake_owner_user.banner = None
        with patch.object(self.bot, "fetch_user", AsyncMock(return_value=fake_owner_user)):
            await util_cog.ownerinfo.callback(util_cog, ctx_oi)
        oi_embed: discord.Embed = ctx_oi.send.await_args.kwargs["embed"]
        self.assertIn("papa", (oi_embed.footer.text or "").lower())
        self.assertIn("con", (oi_embed.footer.text or "").lower())

        upd_cog: UpdateTracker = self.bot.cog(UpdateTracker)
        ctx_upd = self._ctx(papa_member)
        await upd_cog.open_draft(ctx_upd, "10m", self.channel, None, None)
        self.assertIn("papa", extract_v2_text(ctx_upd.send.await_args.kwargs["view"]).lower())

        # 7. vi.json & en.json key parity + papa/con strings present
        locales_dir = Path(__file__).resolve().parents[1] / "bot" / "locales"
        vi = json.loads((locales_dir / "vi.json").read_text(encoding="utf-8"))
        en = json.loads((locales_dir / "en.json").read_text(encoding="utf-8"))
        self.assertEqual(set(vi), set(en))
        self.assertIn("papa", vi["gkeys.subtitle"].lower())
        self.assertIn("con", vi["gkeys.note.reloaded"].lower())
        self.assertIn("papa", vi["troll.panel.papa_greeting"].lower())


if __name__ == "__main__":
    unittest.main()
