from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.utility import format_afk_mention_line, format_afk_message_preview
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.models import (
    BotSettings,
    CoupleData,
    GuildConfig,
    UserAFKData,
    UserEconomy,
    UserLevelData,
)
from bot.main import Moonys
from bot.services.ledger import (
    LOVE_COMMAND_COOLDOWN_SECONDS,
    OWNER_MIN_LOVE_POINTS,
    OWNER_RING_ID,
    OWNER_RING_NAME,
    SWEET_LOVE_LINES,
)
from bot.ui.marriage_v2 import (
    HomeRingSwapButton,
    HomeV2View,
    RingSwapPickerView,
    RingSwapSelect,
)
from bot.ui.v2_factory import extract_v2_text
from bot.utils.discord_io import Problem
from bot.utils.graphics_engine import render_profile_card
from bot.utils.rank_card import render_rank_card
from bot.utils.security_helpers import DEFAULT_BOT_OWNER_ID


def _user_data(uid: int, *, bot: bool = False) -> dict[str, str | bool | None]:
    return {
        "id": str(uid),
        "username": f"user{uid}",
        "discriminator": "0",
        "avatar": "deadbeef" if not bot else None,
        "bot": bot,
    }


class AfkInfExpLoveRingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test",
                Path(":memory:"),
                None,
                owner_id=DEFAULT_BOT_OWNER_ID,
            )
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()

        self.bot._connection.user = discord.ClientUser(
            state=self.bot._connection, data=_user_data(500, bot=True)
        )
        self.server_owner_id = 909
        self.admin_id = 808
        self.member_a_id = 41
        self.member_b_id = 42
        self.outsider_id = 43

        assignments = {
            500: [109],
            DEFAULT_BOT_OWNER_ID: [102],
            self.server_owner_id: [102],
            self.admin_id: [101],
            self.member_a_id: [102],
            self.member_b_id: [102],
            self.outsider_id: [102],
        }
        self.guild = discord.Guild(
            state=self.bot._connection,
            data={
                "id": str(ALLOWED_GUILD_ID),
                "name": "Moonys Upgrade Test",
                "owner_id": str(self.server_owner_id),
                "icon": "guildicon123",
                "member_count": len(assignments),
                "members": [
                    {
                        "user": _user_data(uid, bot=(uid == 500)),
                        "roles": roles,
                        "flags": 0,
                    }
                    for uid, roles in assignments.items()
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
                    },
                    {"id": "101", "position": 6, "name": "Staff", "permissions": "0"},
                    {"id": "102", "position": 1, "name": "Member", "permissions": "0"},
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
        self.bot._connection._guilds[self.guild.id] = self.guild
        self.channel = self.guild.get_channel(201)
        assert isinstance(self.channel, discord.TextChannel)
        await self.bot.db.save(GuildConfig(self.guild.id, staff_roles=[101]))
        await self.bot.db.save(BotSettings(0, 0, bot_admin_ids=[self.admin_id]))

    def _make_ctx(self, author: discord.Member) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.channel
        ctx.author = author
        ctx.interaction = None
        sent_msg = MagicMock(spec=discord.Message)
        sent_msg.id = 777901
        sent_msg.edit = AsyncMock()
        ctx.send = AsyncMock(return_value=sent_msg)
        ctx.reply = AsyncMock(return_value=sent_msg)
        return ctx

    def _make_inter(
        self, user: discord.Member, message: discord.Message | None = None
    ) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild = self.guild
        inter.guild_id = self.guild.id
        inter.channel = self.channel
        inter.user = user
        inter.message = message
        inter.response = MagicMock()
        inter.response.is_done.return_value = False
        inter.response.send_message = AsyncMock()
        inter.response.edit_message = AsyncMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()
        inter.edit_original_response = AsyncMock()
        return inter

    async def test_afk_formatting_and_preview_snippets(self) -> None:
        line = format_afk_mention_line(
            {
                "author_id": 41,
                "channel_id": 201,
                "jump_url": "https://discord.com/channels/100/201/999",
                "snippet": "Alo rảnh không bạn ơi",
                "ts": 1_750_000_000,
            }
        )
        self.assertEqual(
            line,
            "• <@41> tại <#201> ([Đi tới tin nhắn](https://discord.com/channels/100/201/999)) (<t:1750000000:R>): Alo rảnh không bạn ơi",
        )
        self.assertNotIn("[<#", line)

        text_msg = SimpleNamespace(
            clean_content="Xin chào\n`moonys`   " + ("a" * 120),
            attachments=[],
            stickers=[],
            embeds=[],
        )
        preview_text = format_afk_message_preview(text_msg)
        self.assertNotIn("\n", preview_text)
        self.assertNotIn("`", preview_text)
        self.assertLessEqual(len(preview_text), 100)
        self.assertTrue(preview_text.endswith("…"))

        img_msg = SimpleNamespace(
            clean_content="",
            attachments=[SimpleNamespace(filename="anh_meo.png", content_type="image/png")],
            stickers=[],
            embeds=[],
        )
        self.assertEqual(format_afk_message_preview(img_msg), "🖼️ anh_meo.png")

        multi_att_msg = SimpleNamespace(
            clean_content="   ",
            attachments=[
                SimpleNamespace(filename="a.png", content_type="image/png"),
                SimpleNamespace(filename="b.pdf", content_type="application/pdf"),
            ],
            stickers=[],
            embeds=[],
        )
        self.assertEqual(
            format_afk_message_preview(multi_att_msg), "🖼️ Đã gửi 2 hình ảnh/tệp"
        )

        sticker_msg = SimpleNamespace(
            clean_content="",
            attachments=[],
            stickers=[SimpleNamespace(name="Moonys Hug")],
            embeds=[],
        )
        self.assertEqual(
            format_afk_message_preview(sticker_msg), "🏷️ Sticker: Moonys Hug"
        )

        embed_msg = SimpleNamespace(
            clean_content="",
            attachments=[],
            stickers=[],
            embeds=[SimpleNamespace()],
        )
        self.assertEqual(format_afk_message_preview(embed_msg), "📄 Embed")

        empty_msg = SimpleNamespace(
            clean_content="",
            attachments=[],
            stickers=[],
            embeds=[],
        )
        self.assertEqual(format_afk_message_preview(empty_msg), "(tin nhắn trống)")

        util = self.bot.get_cog("Utility")
        assert util is not None
        afk_member = self.guild.get_member(self.member_a_id)
        pinger = self.guild.get_member(self.member_b_id)
        assert afk_member is not None and pinger is not None
        await self.bot.db.save(
            UserAFKData(
                guild_id=self.guild.id,
                id=afk_member.id,
                user_id=afk_member.id,
                reason="Đi ăn tối",
                since_ts=1_750_000_000,
                mentions=[
                    {
                        "author_id": pinger.id,
                        "channel_id": self.channel.id,
                        "jump_url": f"https://discord.com/channels/{self.guild.id}/{self.channel.id}/555",
                        "snippet": "🖼️ cat.png",
                        "ts": 1_750_000_100,
                    }
                ],
            )
        )
        return_msg = MagicMock(spec=discord.Message)
        return_msg.guild = self.guild
        return_msg.author = afk_member
        return_msg.channel = self.channel
        return_msg.content = "Mình quay lại rồi"
        return_msg.mentions = []
        return_msg.type = discord.MessageType.default
        with patch.object(discord.TextChannel, "send", AsyncMock()) as mock_send:
            await util.on_message(return_msg)
            mock_send.assert_awaited_once()
            sent_embed: discord.Embed = mock_send.await_args.kwargs["embed"]
            assert sent_embed.description is not None
            self.assertIn(
                f"tại <#{self.channel.id}> ([Đi tới tin nhắn](https://discord.com/channels/{self.guild.id}/{self.channel.id}/555))",
                sent_embed.description,
            )
            self.assertNotIn("[<#", sent_embed.description)
            allowed: discord.AllowedMentions = mock_send.await_args.kwargs["allowed_mentions"]
            self.assertEqual([u.id for u in allowed.users], [afk_member.id])

    async def test_infinite_exp_two_owner_exclusivity_and_rendering(self) -> None:
        lvl_cog = self.bot.get_cog("Leveling")
        fun_cog = self.bot.get_cog("FunSocial")
        prog_cog = self.bot.get_cog("Progression")
        assert lvl_cog is not None and fun_cog is not None and prog_cog is not None

        bot_owner = self.guild.get_member(DEFAULT_BOT_OWNER_ID)
        srv_owner = self.guild.get_member(self.server_owner_id)
        admin_member = self.guild.get_member(self.admin_id)
        normal_member = self.guild.get_member(self.member_a_id)
        assert (
            bot_owner is not None
            and srv_owner is not None
            and admin_member is not None
            and normal_member is not None
        )

        # Non-owner Bot Admin cannot grant inf EXP
        with self.assertRaises(Problem):
            await lvl_cog.setexp.callback(
                lvl_cog, self._make_ctx(admin_member), admin_member, "inf"
            )

        # Owner cannot grant inf EXP to a non-owner member
        with self.assertRaises(Problem):
            await lvl_cog.setexp.callback(
                lvl_cog, self._make_ctx(bot_owner), normal_member, "inf"
            )

        # Both Owner BOT and Owner Server can set inf EXP on themselves/each other
        await lvl_cog.setexp.callback(
            lvl_cog, self._make_ctx(bot_owner), bot_owner, "inf"
        )
        await lvl_cog.setexp.callback(
            lvl_cog, self._make_ctx(srv_owner), srv_owner, "∞"
        )

        owner_lvl = await self.bot.db.get(UserLevelData, self.guild.id, bot_owner.id)
        owner_econ = await self.bot.db.get(UserEconomy, self.guild.id, bot_owner.id)
        self.assertTrue(owner_lvl.infinite_exp)
        self.assertTrue(owner_econ.infinite_exp)

        # Non-owner Bot Admin cannot overwrite an Owner's infinite EXP
        with self.assertRaises(Problem):
            await lvl_cog.setexp.callback(
                lvl_cog, self._make_ctx(admin_member), bot_owner, "500"
            )

        # Pillow PNG renderers handle infinite_exp=True cleanly with zero division-by-zero
        rank_png = render_rank_card(
            "OwnerMoonys",
            b"",
            1,
            0,
            0,
            0,
            42,
            120,
            "#C8B6FF",
            "online",
            "vi",
            infinite_exp=True,
        )
        self.assertTrue(rank_png.startswith(b"\x89PNG"))

        profile_png = render_profile_card(
            "OwnerMoonys",
            b"",
            rank=1,
            chat_level=1,
            chat_xp_current=0,
            chat_xp_needed=0,
            wallet=0,
            infinite_balance=True,
            infinite_exp=True,
            bank=0,
        )
        self.assertTrue(profile_png.startswith(b"\x89PNG"))

        # /rank, /levels, /profile, and /top level render ∞ cleanly
        rank_ctx = self._make_ctx(bot_owner)
        with patch.object(
            discord.Asset, "read", AsyncMock(return_value=b"")
        ):
            await lvl_cog.rank.callback(lvl_cog, rank_ctx, bot_owner)
        rank_text = extract_v2_text(rank_ctx.send.await_args.kwargs["view"])
        self.assertIn("∞", rank_text)

        levels_ctx = self._make_ctx(bot_owner)
        await lvl_cog.levels.callback(lvl_cog, levels_ctx, 1)
        levels_text = extract_v2_text(levels_ctx.send.await_args.kwargs["view"])
        self.assertIn("Lv. ∞ • ∞ EXP", levels_text)

        top_ctx = self._make_ctx(bot_owner)
        await prog_cog.top.callback(prog_cog, top_ctx, "level")
        top_text = extract_v2_text(top_ctx.send.await_args.kwargs["view"])
        self.assertIn("Lv. ∞ • ∞ EXP", top_text)

        # Setting a finite integer cleanly disables infinite_exp
        await lvl_cog.setexp.callback(
            lvl_cog, self._make_ctx(srv_owner), srv_owner, "1500"
        )
        srv_lvl_after = await self.bot.db.get(UserLevelData, self.guild.id, srv_owner.id)
        self.assertFalse(srv_lvl_after.infinite_exp)
        self.assertEqual(srv_lvl_after.xp, 1500)

    async def test_love_command_plain_text_sweet_lines_and_cooldown(self) -> None:
        mar = self.bot.get_cog("Marriage")
        assert mar is not None
        m_a = self.guild.get_member(self.member_a_id)
        m_b = self.guild.get_member(self.member_b_id)
        single_m = self.guild.get_member(self.outsider_id)
        assert m_a is not None and m_b is not None and single_m is not None
        self.assertGreaterEqual(len(SWEET_LOVE_LINES), 25)

        # Single user gets friendly plain-text prompt to /marry
        single_ctx = self._make_ctx(single_m)
        await mar.love.callback(mar, single_ctx)
        single_msg = single_ctx.send.await_args.args[0]
        self.assertIn("/marry", single_msg)
        self.assertNotIn("view", single_ctx.send.await_args.kwargs)
        self.assertNotIn("embed", single_ctx.send.await_args.kwargs)

        # Seed married couple
        now = 1_760_000_000.0
        self.bot.ledger.clock = lambda: now
        await self.bot.db.save(UserEconomy(self.guild.id, m_a.id, wallet=1000, couple=5001))
        await self.bot.db.save(UserEconomy(self.guild.id, m_b.id, wallet=1000, couple=5001))
        await self.bot.db.save(
            CoupleData(
                self.guild.id,
                5001,
                partners=[m_a.id, m_b.id],
                married_at=int(now) - 3600,
                love_points=10,
                streak=2,
                ring="ring",
            )
        )

        love_ctx = self._make_ctx(m_a)
        await mar.love.callback(mar, love_ctx)
        sent = love_ctx.send.await_args.args[0]
        self.assertTrue(
            sent.startswith(
                f"Người thân yêu {m_a.mention} đã gửi 1 điểm yêu thương cho {m_b.display_name}. "
            )
        )
        self.assertTrue(any(sent.endswith(line) for line in SWEET_LOVE_LINES))
        self.assertNotIn("view", love_ctx.send.await_args.kwargs)
        self.assertNotIn("embed", love_ctx.send.await_args.kwargs)
        allowed: discord.AllowedMentions = love_ctx.send.await_args.kwargs["allowed_mentions"]
        self.assertEqual([u.id for u in allowed.users], [m_a.id])

        couple_after = await self.bot.db.find(CoupleData, self.guild.id, 5001)
        assert couple_after is not None
        self.assertEqual(couple_after.love_points, 11)

        # Immediate repeat within 30m hits cooldown without adding points
        cd_ctx = self._make_ctx(m_a)
        await mar.love.callback(mar, cd_ctx)
        self.assertIn("⏳", cd_ctx.send.await_args.args[0])
        couple_cd = await self.bot.db.find(CoupleData, self.guild.id, 5001)
        assert couple_cd is not None
        self.assertEqual(couple_cd.love_points, 11)

        # Advance 30 minutes -> succeeds again
        now += LOVE_COMMAND_COOLDOWN_SECONDS + 5
        love2_ctx = self._make_ctx(m_a)
        await mar.love.callback(mar, love2_ctx)
        couple_after2 = await self.bot.db.find(CoupleData, self.guild.id, 5001)
        assert couple_after2 is not None
        self.assertEqual(couple_after2.love_points, 12)

    async def test_home_wedding_ring_swap_for_normal_and_owner_couples(self) -> None:
        mar = self.bot.get_cog("Marriage")
        assert mar is not None
        m_a = self.guild.get_member(self.member_a_id)
        m_b = self.guild.get_member(self.member_b_id)
        outsider = self.guild.get_member(self.outsider_id)
        bot_owner = self.guild.get_member(DEFAULT_BOT_OWNER_ID)
        assert (
            m_a is not None
            and m_b is not None
            and outsider is not None
            and bot_owner is not None
        )

        await self.bot.db.save(
            UserEconomy(
                self.guild.id,
                m_a.id,
                wallet=5000,
                couple=6001,
                inventory={"gold_ring": 1},
            )
        )
        await self.bot.db.save(UserEconomy(self.guild.id, m_b.id, wallet=2000, couple=6001))
        await self.bot.db.save(
            CoupleData(
                self.guild.id,
                6001,
                partners=[m_a.id, m_b.id],
                married_at=1_750_000_000,
                love_points=125,
                streak=14,
                tier=2,
                bank=3500,
                ring="ring",
            )
        )

        home_ctx = self._make_ctx(m_a)
        await mar.home.callback(mar, home_ctx, "view")
        home_view: HomeV2View = home_ctx.send.await_args.kwargs["view"]
        swap_btn = next(
            c for c in home_view.walk_children() if isinstance(c, HomeRingSwapButton)
        )

        # Outsider blocked by HomeV2View.interaction_check
        self.assertFalse(await home_view.interaction_check(self._make_inter(outsider)))

        # Partner B owns 0 other rings -> gets friendly /shop message
        inter_b = self._make_inter(m_b, home_ctx.send.return_value)
        await swap_btn.callback(inter_b)
        inter_b.response.send_message.assert_awaited_once()
        empty_view = inter_b.response.send_message.await_args.kwargs["view"]
        self.assertIn("/shop", extract_v2_text(empty_view))

        # Partner A owns gold_ring -> opens RingSwapPickerView and swaps ring -> gold_ring
        inter_a = self._make_inter(m_a, home_ctx.send.return_value)
        await swap_btn.callback(inter_a)
        picker_view = inter_a.response.send_message.await_args.kwargs["view"]
        self.assertIsInstance(picker_view, RingSwapPickerView)
        select = next(
            c for c in picker_view.walk_children() if isinstance(c, RingSwapSelect)
        )
        self.assertEqual([opt.value for opt in select.options], ["gold_ring"])

        select._values = ["gold_ring"]
        inter_select = self._make_inter(m_a)
        await select.callback(inter_select)

        updated_couple = await self.bot.db.find(CoupleData, self.guild.id, 6001)
        updated_wallet_a = await self.bot.db.get(UserEconomy, self.guild.id, m_a.id)
        assert updated_couple is not None
        self.assertEqual(updated_couple.ring, "gold_ring")
        # All couple progress preserved intact
        self.assertEqual(updated_couple.love_points, 125)
        self.assertEqual(updated_couple.streak, 14)
        self.assertEqual(updated_couple.tier, 2)
        self.assertEqual(updated_couple.bank, 3500)
        # gold_ring consumed, old "ring" returned to inventory
        self.assertEqual(updated_wallet_a.inventory.get("gold_ring", 0), 0)
        self.assertEqual(updated_wallet_a.inventory.get("ring", 0), 1)
        self.assertIn("Nhẫn vàng", extract_v2_text(picker_view))

        # Owner couple can freely swap between shop rings and 👑 Nhẫn Owner BOT without putting owner_bot into inventory
        await self.bot.db.save(
            UserEconomy(
                self.guild.id,
                bot_owner.id,
                wallet=50_000,
                couple=6002,
                inventory={"diamond_ring": 1},
            )
        )
        await self.bot.db.save(
            UserEconomy(self.guild.id, outsider.id, wallet=1000, couple=6002)
        )
        await self.bot.db.save(
            CoupleData(
                self.guild.id,
                6002,
                partners=[bot_owner.id, outsider.id],
                married_at=1_750_000_000,
                love_points=OWNER_MIN_LOVE_POINTS,
                streak=365,
                tier=5,
                ring=OWNER_RING_ID,
            )
        )

        c1 = await self.bot.ledger.swap_couple_ring(
            self.guild.id, bot_owner.id, "diamond_ring", owner_privilege=True
        )
        self.assertEqual(c1.ring, "diamond_ring")
        w_owner_mid = await self.bot.db.get(UserEconomy, self.guild.id, bot_owner.id)
        self.assertNotIn(OWNER_RING_ID, w_owner_mid.inventory)
        self.assertEqual(w_owner_mid.inventory.get("diamond_ring", 0), 0)

        # Swapping back to OWNER_RING_ID is free and returns diamond_ring to inventory
        c2 = await self.bot.ledger.swap_couple_ring(
            self.guild.id, bot_owner.id, OWNER_RING_ID, owner_privilege=True
        )
        self.assertEqual(c2.ring, OWNER_RING_ID)
        self.assertIn(OWNER_RING_NAME, extract_v2_text(
            HomeV2View(self.bot, self.guild, bot_owner, c2, is_owner_couple=True)
        ))
        w_owner_end = await self.bot.db.get(UserEconomy, self.guild.id, bot_owner.id)
        self.assertEqual(w_owner_end.inventory.get("diamond_ring", 0), 1)
        self.assertNotIn(OWNER_RING_ID, w_owner_end.inventory)


if __name__ == "__main__":
    unittest.main()
