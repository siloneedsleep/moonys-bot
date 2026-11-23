from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.giveaway import (
    render_giveaway_card,
    render_giveaway_embed,
    render_giveaway_header,
    validate_emoji,
    validate_optional_emoji,
)
from bot.config import DEFAULT_TARGET_GUILD_ID, Settings
from bot.database.models import (
    AutoResponderRule,
    BirthdayConfig,
    GiveawayData,
    GiveawayTemplateConfig,
    GreeterConfig,
    GuildConfig,
)
from bot.main import Moonys
from bot.ui.autoresponder_v2 import AutoResponderPanelView
from bot.ui.birthday_v2 import render_birthday_preview
from bot.ui.embed_builder_v2 import (
    EmbedBuilderView,
    EmbedDraft,
    EmbedFieldDraft,
    _format_preview_text,
)
from bot.ui.greeter_v2 import render_greeter_tab_preview
from bot.ui.v2_factory import extract_v2_text
from bot.utils.birthday_helper import build_birthday_celebration_payload
from bot.utils.discord_io import Problem
from bot.utils.emoji_helper import resolve_emoji_shortcodes, resolve_single_emoji
from bot.utils.greeter_helper import build_greeter_payload, build_greeter_v2_view


class _FormattedEmoji:
    def __init__(
        self,
        name: str,
        emoji_id: int,
        *,
        animated: bool = False,
        available: bool = True,
    ) -> None:
        self.name = name
        self.id = emoji_id
        self.animated = animated
        self.available = available

    def __str__(self) -> str:
        prefix = "a" if self.animated else ""
        return f"<{prefix}:{self.name}:{self.id}>"


def _user_data(key: int) -> dict[str, Any]:
    return {
        "id": str(key),
        "username": f"user{key}",
        "discriminator": "0",
        "avatar": None,
        "bot": key == 500,
    }


class EmojiHelperUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.static_emoji = _FormattedEmoji("ast_dcr_buomxanh", 111222333444555666)
        self.anim_emoji = _FormattedEmoji(
            "sparkle_star", 999888777666555444, animated=True
        )
        self.unavail_guild_emoji = _FormattedEmoji(
            "nitro_moon", 123123123123123123, available=False
        )
        self.exact_upper = _FormattedEmoji("Moon", 200000000000000001)
        self.exact_lower = _FormattedEmoji("moon", 200000000000000002)

        self.guild = SimpleNamespace(
            emojis=(
                self.static_emoji,
                self.anim_emoji,
                self.unavail_guild_emoji,
                self.exact_upper,
                self.exact_lower,
                _FormattedEmoji("shared_gem", 300000000000000001),
            )
        )
        self.bot = SimpleNamespace(
            emojis=(
                _FormattedEmoji("shared_gem", 400000000000000001),
                _FormattedEmoji("nitro_moon", 400000000000000002, animated=True),
                _FormattedEmoji("bot_only_leaf", 400000000000000003),
            )
        )

    def test_static_and_animated_resolution(self) -> None:
        text = "Chào bạn :ast_dcr_buomxanh: và :sparkle_star:!"
        resolved = resolve_emoji_shortcodes(text, self.guild)  # type: ignore[arg-type]
        self.assertEqual(
            resolved,
            "Chào bạn <:ast_dcr_buomxanh:111222333444555666> và <a:sparkle_star:999888777666555444>!",
        )

    def test_case_insensitive_and_exact_priority(self) -> None:
        self.assertEqual(
            resolve_emoji_shortcodes(":AST_DCR_BUOMXANH:", self.guild),  # type: ignore[arg-type]
            "<:ast_dcr_buomxanh:111222333444555666>",
        )
        # Exact case takes priority when both Moon and moon exist
        self.assertEqual(
            resolve_emoji_shortcodes(":Moon: :moon: :MOON:", self.guild),  # type: ignore[arg-type]
            "<:Moon:200000000000000001> <:moon:200000000000000002> <:Moon:200000000000000001>",
        )

    def test_adjacent_unicode_symbols_and_back_to_back(self) -> None:
        text = "ᦅᵜ₊°:ast_dcr_buomxanh: :ast_dcr_buomxanh::sparkle_star:•"
        resolved = resolve_emoji_shortcodes(text, self.guild)  # type: ignore[arg-type]
        self.assertEqual(
            resolved,
            "ᦅᵜ₊°<:ast_dcr_buomxanh:111222333444555666> <:ast_dcr_buomxanh:111222333444555666><a:sparkle_star:999888777666555444>•",
        )

    def test_preserves_formatted_urls_timestamps_and_code(self) -> None:
        text = (
            "Đã format <:ast_dcr_buomxanh:999> <a:sparkle_star:888>\n"
            "Link https://example.com/:ast_dcr_buomxanh:/x và http://a.b/:sparkle_star:\n"
            "Giờ <t:1700000000:R> và <t:1700000000>\n"
            "Inline `:ast_dcr_buomxanh:` và ``:sparkle_star:``\n"
            "```\n:ast_dcr_buomxanh:\n:sparkle_star:\n```\n"
            "Ngoài code: :ast_dcr_buomxanh:"
        )
        expected = (
            "Đã format <:ast_dcr_buomxanh:999> <a:sparkle_star:888>\n"
            "Link https://example.com/:ast_dcr_buomxanh:/x và http://a.b/:sparkle_star:\n"
            "Giờ <t:1700000000:R> và <t:1700000000>\n"
            "Inline `:ast_dcr_buomxanh:` và ``:sparkle_star:``\n"
            "```\n:ast_dcr_buomxanh:\n:sparkle_star:\n```\n"
            "Ngoài code: <:ast_dcr_buomxanh:111222333444555666>"
        )
        self.assertEqual(
            resolve_emoji_shortcodes(text, self.guild, bot=self.bot),  # type: ignore[arg-type]
            expected,
        )

    def test_unmatched_priority_and_unavailable_handling(self) -> None:
        # Guild priority over bot for shared_gem; unavailable guild nitro_moon falls back to available bot nitro_moon;
        # unknown stays untouched.
        text = ":shared_gem: :nitro_moon: :bot_only_leaf: :unknown_emoji:"
        resolved = resolve_emoji_shortcodes(text, self.guild, bot=self.bot)  # type: ignore[arg-type]
        self.assertEqual(
            resolved,
            "<:shared_gem:300000000000000001> <a:nitro_moon:400000000000000002> <:bot_only_leaf:400000000000000003> :unknown_emoji:",
        )
        # Without bot fallback, unavailable guild emoji stays untouched
        self.assertEqual(
            resolve_emoji_shortcodes(":nitro_moon: :unknown_emoji:", self.guild),  # type: ignore[arg-type]
            ":nitro_moon: :unknown_emoji:",
        )
        self.assertEqual(resolve_emoji_shortcodes("", None), "")
        self.assertEqual(
            resolve_emoji_shortcodes("plain :ast_dcr_buomxanh:", None),
            "plain :ast_dcr_buomxanh:",
        )
        # Attribute fallback when custom emoji object lacks formatted __str__
        no_str_guild = SimpleNamespace(
            emojis=(SimpleNamespace(name="raw_em", id=555666777, animated=True, available=True),)
        )
        self.assertEqual(
            resolve_emoji_shortcodes(":raw_em:", no_str_guild),  # type: ignore[arg-type]
            "<a:raw_em:555666777>",
        )

    def test_resolve_single_emoji(self) -> None:
        g = self.guild
        b = self.bot
        self.assertIsNone(resolve_single_emoji(None, g, bot=b))  # type: ignore[arg-type]
        self.assertIsNone(resolve_single_emoji("   ", g, bot=b))  # type: ignore[arg-type]
        self.assertEqual(
            resolve_single_emoji(" <:flower:123456789012345678> ", g, bot=b),  # type: ignore[arg-type]
            "<:flower:123456789012345678>",
        )
        self.assertEqual(
            resolve_single_emoji(" <a:sp:987654321098765432> ", g, bot=b),  # type: ignore[arg-type]
            "<a:sp:987654321098765432>",
        )
        self.assertEqual(
            resolve_single_emoji(":ast_dcr_buomxanh:", g, bot=b),  # type: ignore[arg-type]
            "<:ast_dcr_buomxanh:111222333444555666>",
        )
        self.assertEqual(
            resolve_single_emoji("AST_DCR_BUOMXANH", g, bot=b),  # type: ignore[arg-type]
            "<:ast_dcr_buomxanh:111222333444555666>",
        )
        self.assertEqual(
            resolve_single_emoji(":bot_only_leaf:", g, bot=b),  # type: ignore[arg-type]
            "<:bot_only_leaf:400000000000000003>",
        )
        self.assertEqual(resolve_single_emoji(" 🎉 ", g, bot=b), "🎉")  # type: ignore[arg-type]
        self.assertEqual(
            resolve_single_emoji(" :missing_one: ", g, bot=b),  # type: ignore[arg-type]
            ":missing_one:",
        )
        self.assertEqual(
            resolve_single_emoji(" plain_text ", g, bot=b),  # type: ignore[arg-type]
            "plain_text",
        )


class EmojiRenderIntegrationTests(unittest.IsolatedAsyncioTestCase):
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
                "id": str(DEFAULT_TARGET_GUILD_ID),
                "name": "Moonys",
                "owner_id": "99",
                "member_count": 2,
                "members": [
                    {"user": _user_data(500), "roles": [], "flags": 0},
                    {"user": _user_data(99), "roles": [], "flags": 0},
                ],
                "roles": [
                    {
                        "id": str(DEFAULT_TARGET_GUILD_ID),
                        "name": "@everyone",
                        "permissions": str(
                            discord.Permissions(
                                view_channel=True, send_messages=True
                            ).value
                        ),
                    }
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
                "emojis": [
                    {
                        "id": "111222333444555666",
                        "name": "ast_dcr_buomxanh",
                        "animated": False,
                        "available": True,
                        "roles": [],
                    },
                    {
                        "id": "999888777666555444",
                        "name": "sparkle_star",
                        "animated": True,
                        "available": True,
                        "roles": [],
                    },
                ],
            },
        )
        self.bot._connection._guilds[self.guild.id] = self.guild

    async def test_autoresponder_and_panel_resolve_shortcodes_at_render_time(self) -> None:
        from bot.cogs.autoresponder import (
            build_autoresponder_embed,
            render_autoresponder_text,
        )

        cog = self.bot.get_cog("AutoResponder")
        self.assertIsNotNone(cog)
        member = self.guild.get_member(99)
        channel = self.guild.get_channel(201)
        assert member is not None and isinstance(channel, discord.TextChannel)

        rule = AutoResponderRule(
            rule_id="abc123",
            guild_id=self.guild.id,
            trigger="hello",
            response_text="Chào {user} °:ast_dcr_buomxanh: và `:ast_dcr_buomxanh:`",
            use_embed=True,
            embed_title=":sparkle_star: Chào mừng",
            enabled=True,
        )
        await cog.save_rule(rule)

        incoming = MagicMock(spec=discord.Message)
        incoming.guild = self.guild
        incoming.channel = channel
        incoming.author = member
        incoming.content = "hello world"
        incoming.reply = AsyncMock()

        rendered_plain = render_autoresponder_text(rule.response_text, incoming, bot=self.bot)
        self.assertIn("<:ast_dcr_buomxanh:111222333444555666>", rendered_plain)
        self.assertIn("`:ast_dcr_buomxanh:`", rendered_plain)

        embed = build_autoresponder_embed(rule, incoming, bot=self.bot)
        self.assertEqual(embed.title, "<a:sparkle_star:999888777666555444> Chào mừng")
        self.assertIn("<:ast_dcr_buomxanh:111222333444555666>", embed.description or "")

        with patch.object(discord.TextChannel, "send", AsyncMock()):
            await cog.on_message(incoming)
        incoming.reply.assert_awaited_once()
        sent_embed = incoming.reply.await_args.kwargs["embed"]
        self.assertIn("<:ast_dcr_buomxanh:111222333444555666>", sent_embed.description)

        panel = AutoResponderPanelView(self.bot, cog, self.guild, [rule], lang="vi")
        self.assertIn("<:ast_dcr_buomxanh:111222333444555666>", panel.full_text)
        # Saved template itself remains untouched with the original :shortcode:
        self.assertIn("°:ast_dcr_buomxanh:", rule.response_text)

    async def test_greeter_admin_embed_builder_and_birthday_resolution(self) -> None:
        member = self.guild.get_member(99)
        channel = self.guild.get_channel(201)
        assert member is not None and isinstance(channel, discord.TextChannel)

        # 1. Greeter: welcome_1 (V2 + footer), welcome_2 (plain), goodbye (V2)
        greeter = GreeterConfig(
            welcome_1_channel_id=channel.id,
            welcome_1_use_embed=True,
            welcome_1_outside_text=":sparkle_star: {user}",
            welcome_1_title="Chào :ast_dcr_buomxanh:",
            welcome_1_description="Đến với **{server}** :sparkle_star:",
            welcome_1_footer="Footer :ast_dcr_buomxanh:",
            welcome_2_channel_id=channel.id,
            welcome_2_use_embed=False,
            welcome_2_outside_text="Chào {username} :ast_dcr_buomxanh:",
            goodbye_channel_id=channel.id,
            goodbye_use_embed=True,
            goodbye_outside_text=":ast_dcr_buomxanh: Bye {username}",
            goodbye_title="Tạm biệt :sparkle_star:",
            goodbye_description="Hẹn gặp lại :ast_dcr_buomxanh:",
        )
        v2_w1 = build_greeter_v2_view(greeter, "welcome_1", member, self.guild, bot=self.bot)
        self.assertIsNotNone(v2_w1)
        assert v2_w1 is not None
        text_w1 = extract_v2_text(v2_w1)
        self.assertIn("<a:sparkle_star:999888777666555444>", text_w1)
        self.assertEqual(text_w1.count("<:ast_dcr_buomxanh:111222333444555666>"), 2)

        w2_content, w2_embed = build_greeter_payload(
            greeter, "welcome_2", member, self.guild, bot=self.bot
        )
        self.assertIsNone(w2_embed)
        self.assertIn("<:ast_dcr_buomxanh:111222333444555666>", w2_content or "")

        v2_bye = build_greeter_v2_view(greeter, "goodbye", member, self.guild, bot=self.bot)
        self.assertIsNotNone(v2_bye)
        assert v2_bye is not None
        text_bye = extract_v2_text(v2_bye)
        self.assertIn("<a:sparkle_star:999888777666555444>", text_bye)
        self.assertIn("<:ast_dcr_buomxanh:111222333444555666>", text_bye)

        tab_preview = render_greeter_tab_preview(
            self.guild, greeter, "welcome_1", sample_member=None, lang="vi", bot=self.bot
        )
        self.assertIn("<a:sparkle_star:999888777666555444>", tab_preview)

        # 2. EmbedBuilder draft + preview + publish
        draft = EmbedDraft(
            title="Tiêu đề :sparkle_star:",
            description="Nội dung °:ast_dcr_buomxanh:",
            outside_content="Ngoài :ast_dcr_buomxanh:",
            author_name="Tác giả :sparkle_star:",
            footer_text="Chân :ast_dcr_buomxanh:",
            fields=[EmbedFieldDraft(name="Mục :ast_dcr_buomxanh:", value="Giá trị :sparkle_star:")],
        )
        preview = _format_preview_text(draft, "vi", guild=self.guild, bot=self.bot)
        self.assertIn("<:ast_dcr_buomxanh:111222333444555666>", preview)
        self.assertIn("<a:sparkle_star:999888777666555444>", preview)

        built_embed = draft.to_embed("vi", guild=self.guild, bot=self.bot)
        self.assertEqual(built_embed.title, "Tiêu đề <a:sparkle_star:999888777666555444>")
        self.assertIn("°<:ast_dcr_buomxanh:111222333444555666>", built_embed.description or "")
        self.assertEqual(built_embed.author.name, "Tác giả <a:sparkle_star:999888777666555444>")
        self.assertEqual(built_embed.fields[0].name, "Mục <:ast_dcr_buomxanh:111222333444555666>")
        self.assertEqual(built_embed.fields[0].value, "Giá trị <a:sparkle_star:999888777666555444>")
        self.assertEqual(built_embed.footer.text, "Chân <:ast_dcr_buomxanh:111222333444555666>")

        builder = EmbedBuilderView(self.bot, self.guild, member.id, channel, draft=draft)
        self.assertIn("<a:sparkle_star:999888777666555444>", extract_v2_text(builder))
        pub_inter = MagicMock(spec=discord.Interaction)
        pub_inter.client = self.bot
        pub_inter.guild = self.guild
        pub_inter.user = member
        pub_inter.response.is_done.return_value = False
        pub_inter.response.defer = AsyncMock()
        pub_inter.edit_original_response = AsyncMock()
        with patch.object(
            discord.TextChannel,
            "send",
            AsyncMock(return_value=SimpleNamespace(jump_url="https://discord.com/x")),
        ) as mock_send:
            await builder.publish(pub_inter)
            pub_kwargs = mock_send.await_args.kwargs
            self.assertEqual(pub_kwargs["content"], "Ngoài <:ast_dcr_buomxanh:111222333444555666>")
            self.assertEqual(
                pub_kwargs["embed"].title, "Tiêu đề <a:sparkle_star:999888777666555444>"
            )

        # 3. Admin /say (plain + V2 embed)
        admin_cog = self.bot.get_cog("Admin")
        self.assertIsNotNone(admin_cog)
        say_ctx = MagicMock(spec=commands.Context)
        say_ctx.bot = self.bot
        say_ctx.guild = self.guild
        say_ctx.author = member
        say_ctx.channel = channel
        say_ctx.message = MagicMock()
        say_ctx.message.attachments = []
        say_ctx.message.reference = None
        say_ctx.message.delete = AsyncMock()
        with (
            patch.object(admin_cog, "_simulate_typing", AsyncMock()),
            patch.object(discord.TextChannel, "send", AsyncMock(return_value=MagicMock())) as mock_send,
        ):
            await admin_cog.say_prefix.callback(
                admin_cog, say_ctx, message="Thông báo :ast_dcr_buomxanh:"
            )
            self.assertEqual(
                mock_send.await_args.kwargs["content"],
                "Thông báo <:ast_dcr_buomxanh:111222333444555666>",
            )
            await admin_cog._deliver_human_say(
                self.guild,
                channel,
                "Nội dung :ast_dcr_buomxanh:",
                lang="vi",
                use_embed=True,
                title="Tiêu đề :sparkle_star:",
            )
            v2_say_text = extract_v2_text(mock_send.await_args.kwargs["view"])
            self.assertIn("<a:sparkle_star:999888777666555444>", v2_say_text)
            self.assertIn("<:ast_dcr_buomxanh:111222333444555666>", v2_say_text)

            rules_inter = MagicMock(spec=discord.Interaction)
            rules_inter.client = self.bot
            rules_inter.guild = self.guild
            rules_inter.user = member
            rules_inter.channel = channel
            rules_inter.response.is_done.return_value = False
            rules_inter.response.defer = AsyncMock(
                side_effect=lambda *a, **kw: setattr(
                    rules_inter.response.is_done, "return_value", True
                )
            )
            rules_inter.response.send_message = AsyncMock()
            rules_inter.edit_original_response = AsyncMock()
            rules_inter.followup.send = AsyncMock()
            with patch(
                "bot.cogs.admin.t",
                side_effect=lambda lang, key, **kw: (
                    "Nội quy :sparkle_star:"
                    if key == "rules.embed.title"
                    else (
                        "Chào mừng :ast_dcr_buomxanh:"
                        if key == "rules.embed.description"
                        else key
                    )
                ),
            ):
                await admin_cog.rules.callback(admin_cog, rules_inter, channel=channel)
            v2_rules_text = extract_v2_text(mock_send.await_args.kwargs["view"])
            self.assertIn("<a:sparkle_star:999888777666555444>", v2_rules_text)
            self.assertIn("<:ast_dcr_buomxanh:111222333444555666>", v2_rules_text)

        # 4. Birthday payload & preview
        bd_cfg = BirthdayConfig(
            outside_text=":sparkle_star: CMSN {user}",
            embed_title="Happy :ast_dcr_buomxanh:",
            embed_description="Chúc {username} vui vẻ :sparkle_star:",
        )
        bd_out, bd_embed, _ = build_birthday_celebration_payload(
            self.guild, member, bd_cfg, age=20, lang="vi", bot=self.bot
        )
        self.assertTrue(bd_out.startswith("<a:sparkle_star:999888777666555444>"))
        self.assertEqual(bd_embed.title, "Happy <:ast_dcr_buomxanh:111222333444555666>")
        self.assertIn("<a:sparkle_star:999888777666555444>", bd_embed.description or "")
        self.assertIn(
            "<:ast_dcr_buomxanh:111222333444555666>",
            render_birthday_preview(self.guild, bd_cfg, sample_member=None, bot=self.bot),
        )

    async def test_giveaway_validators_and_cards_resolve_shortcodes(self) -> None:
        self.assertEqual(
            validate_emoji(":ast_dcr_buomxanh:", "🎉", guild=self.guild, bot=self.bot),
            "<:ast_dcr_buomxanh:111222333444555666>",
        )
        self.assertEqual(
            validate_emoji("sparkle_star", "🎉", guild=self.guild, bot=self.bot),
            "<a:sparkle_star:999888777666555444>",
        )
        self.assertEqual(
            validate_optional_emoji(":ast_dcr_buomxanh:", guild=self.guild, bot=self.bot),
            "<:ast_dcr_buomxanh:111222333444555666>",
        )
        with self.assertRaises(Problem):
            validate_optional_emoji(":not_in_guild:", guild=self.guild, bot=self.bot)

        tpl = GiveawayTemplateConfig(
            outside_text_active=":sparkle_star: **Giveaway** :sparkle_star:",
            title_active="✨ :ast_dcr_buomxanh: Start ✨",
            prize_template=":ast_dcr_buomxanh: **{prize}**",
            host_line=":ast_dcr_buomxanh: Host: {host}",
            ends_line=":sparkle_star: Ends: {time}",
            entrants_line=":ast_dcr_buomxanh: Count: {count}",
            footer_template=":sparkle_star: {winners_count} winner",
            join_button_emoji=":ast_dcr_buomxanh:",
            join_button_label="Tham gia",
            list_button_emoji=":sparkle_star:",
            list_button_label="Danh sách",
            customized=True,
        )
        cfg = GuildConfig(
            guild_id=self.guild.id,
            giveaway_header_emoji=":sparkle_star:",
            giveaway_bullet_emoji=":ast_dcr_buomxanh:",
        )
        gw = GiveawayData(
            guild_id=self.guild.id,
            id=88001,
            channel_id=201,
            host_id=99,
            prize="Nitro :sparkle_star:",
            winners_count=1,
            ends_at=1_800_000_000,
            created_at=1_799_996_400,
        )

        # Render-time shortcode resolution on customized template (texts + buttons)
        card = render_giveaway_card(gw, "vi", guild=self.guild, config=cfg, template=tpl, bot=self.bot)
        self.assertIn("<a:sparkle_star:999888777666555444>", card.full_text)
        self.assertIn("<:ast_dcr_buomxanh:111222333444555666>", card.full_text)
        self.assertIsNotNone(card.join_button.emoji)
        assert card.join_button.emoji is not None
        self.assertTrue(card.join_button.emoji.is_custom_emoji())
        self.assertEqual(card.join_button.emoji.id, 111222333444555666)
        self.assertIsNotNone(card.list_button.emoji)
        assert card.list_button.emoji is not None
        self.assertTrue(card.list_button.emoji.is_custom_emoji())
        self.assertEqual(card.list_button.emoji.id, 999888777666555444)

        # Legacy uncustomized config shortcodes also resolve smoothly
        legacy_header = render_giveaway_header(gw, cfg, "vi", guild=self.guild, bot=self.bot)
        self.assertIn("<a:sparkle_star:999888777666555444>", legacy_header)
        legacy_embed = render_giveaway_embed(gw, "vi", guild=self.guild, config=cfg, template=tpl, bot=self.bot)
        self.assertIn("<:ast_dcr_buomxanh:111222333444555666>", legacy_embed.title or "")
        self.assertIn("<a:sparkle_star:999888777666555444>", legacy_embed.footer.text or "")


if __name__ == "__main__":
    unittest.main()
