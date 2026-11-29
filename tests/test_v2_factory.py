from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from bot.ui.v2_factory import (
    MAX_V2_COMPONENTS,
    MAX_V2_TEXT_BUDGET,
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    clamp_text,
    extract_v2_text,
    footer_caption,
    is_valid_http_url,
    palette_for_tone,
    render_progress_bar,
    safe_emoji,
)
from bot.ui.views import HelpPage, HelpView
from bot.utils.embed_factory import Tone


class V2FactoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_help_long_section_breaks_at_line_boundary(self) -> None:
        first = "A" * 1400
        second = "B" * 1400
        page = HelpPage(title="Help", subtitle="", sections=[first + "\n" + second])
        view = HelpView(1, [("all", "All", "")], AsyncMock(return_value=page), initial_page=page)
        self.assertIn(first, extract_v2_text(view))
        self.assertNotIn("B" * 100, extract_v2_text(view))
        view.page_index = 1
        view.apply_page(page)
        self.assertIn(second, extract_v2_text(view))

    def test_palette_and_tone_mapping(self) -> None:
        self.assertEqual(V2Palette.BRAND, 0xC8B6FF)
        self.assertEqual(V2Palette.GOLD, 0xF5B041)
        self.assertEqual(V2Palette.LOVE, 0xFF6B8B)
        self.assertEqual(V2Palette.SUCCESS, 0x2ECC71)
        self.assertEqual(V2Palette.WARNING, 0xF1C40F)
        self.assertEqual(V2Palette.DANGER, 0xE74C3C)
        self.assertEqual(V2Palette.SLATE, 0x2B2D31)
        self.assertEqual(palette_for_tone(Tone.BRAND), V2Palette.BRAND)
        self.assertEqual(palette_for_tone(Tone.LOVE), V2Palette.LOVE)
        self.assertEqual(palette_for_tone(Tone.SUCCESS), V2Palette.SUCCESS)
        self.assertEqual(palette_for_tone(Tone.WARN), V2Palette.WARNING)
        self.assertEqual(palette_for_tone(Tone.DANGER), V2Palette.DANGER)

    def test_url_and_emoji_validators(self) -> None:
        self.assertTrue(is_valid_http_url("https://cdn.example.com/avatar.png"))
        self.assertTrue(is_valid_http_url("http://example.com/a.gif"))
        for bad in (
            None,
            "",
            "   ",
            "ftp://example.com/a.png",
            "javascript:alert(1)",
            "https://example.com/has space.png",
            MagicMock(),
        ):
            self.assertFalse(is_valid_http_url(bad), f"Expected invalid URL: {bad!r}")

        custom = safe_emoji("<:moon:123456789012345678>")
        self.assertIsNotNone(custom)
        assert custom is not None
        self.assertEqual(custom.id, 123456789012345678)

        unicode_emoji = safe_emoji("🎉")
        self.assertIsNotNone(unicode_emoji)

        for bad_emoji in (None, "", "   ", "ascii", "<:broken>", "has space", MagicMock()):
            self.assertIsNone(safe_emoji(bad_emoji))

    def test_clamp_text_and_progress_bar_edge_cases(self) -> None:
        self.assertEqual(clamp_text("hello world", 50), "hello world")
        self.assertEqual(clamp_text("hello world", 0), "")
        self.assertEqual(clamp_text("hello world", 1), "…")
        clamped = clamp_text("hello world", 8)
        self.assertLessEqual(len(clamped), 8)
        self.assertTrue(clamped.endswith("…"))

        self.assertEqual(render_progress_bar(0, 0, width=6), "▱▱▱▱▱▱")
        self.assertEqual(render_progress_bar(-5, 10, width=5), "▱▱▱▱▱")
        self.assertEqual(render_progress_bar(5, 10, width=10), "▰▰▰▰▰▱▱▱▱▱")
        self.assertEqual(render_progress_bar(25, 10, width=5), "▰▰▰▰▰")
        self.assertEqual(
            render_progress_bar(3, 4, width=4, filled="█", empty="░"), "███░"
        )
        self.assertEqual(footer_caption("Rank #1"), "-# ✦ Moonys Community • Rank #1")
        self.assertEqual(footer_caption(""), "-# ✦ Moonys Community")

    def test_card_anatomy_degradation_and_budget_guards(self) -> None:
        valid_view = ComponentV2Factory.build_card(
            title="Hồ sơ Moonys",
            emoji="💎",
            subtitle="Thống kê tài sản",
            sections=["▸ Ví: `1,000`", "▸ Bậc: **VIP**"],
            thumbnail_url="https://cdn.example.com/thumb.png",
            banner_url="https://cdn.example.com/banner.gif",
            outside_text="Xin chào <@42>!",
            accent_color=V2Palette.GOLD,
            footer_text="Xếp hạng #1",
        )
        self.assertIsInstance(valid_view.children[0], discord.ui.TextDisplay)
        self.assertEqual(valid_view.children[0].content, "Xin chào <@42>!")
        container = valid_view.children[1]
        self.assertIsInstance(container, discord.ui.Container)
        self.assertEqual(container.accent_color, V2Palette.GOLD)
        self.assertTrue(
            any(isinstance(c, discord.ui.Section) and isinstance(c.accessory, discord.ui.Thumbnail) for c in container.children)
        )
        self.assertTrue(
            any(isinstance(c, discord.ui.MediaGallery) for c in container.children)
        )
        self.assertLessEqual(valid_view.total_children_count, MAX_V2_COMPONENTS)

        degraded = ComponentV2Factory.build_card(
            title="Không có ảnh",
            sections=["Nội dung thử nghiệm"],
            thumbnail_url="javascript:alert(1)",
            banner_url="",
            accent_color=V2Palette.BRAND,
        )
        degraded_box = degraded.children[0]
        self.assertIsInstance(degraded_box, discord.ui.Container)
        self.assertFalse(any(isinstance(c, discord.ui.Thumbnail) for c in degraded.walk_children()))
        self.assertFalse(any(isinstance(c, discord.ui.MediaGallery) for c in degraded.walk_children()))

        huge_sections = ["A" * 2500, "B" * 2500, "C" * 1500]
        huge_view = ComponentV2Factory.build_card(
            title="Giới hạn ký tự",
            sections=huge_sections,
            outside_text="X" * 900,
        )
        combined = extract_v2_text(huge_view)
        self.assertLessEqual(len(combined), MAX_V2_TEXT_BUDGET)
        self.assertLessEqual(huge_view.total_children_count, MAX_V2_COMPONENTS)

    async def test_base_view_ownership_lock_and_timeout_cleanup(self) -> None:
        view = BaseV2LayoutView(author_id=42, timeout=30.0)
        btn: discord.ui.Button[BaseV2LayoutView] = discord.ui.Button(
            label="Test", style=discord.ButtonStyle.primary
        )
        row: discord.ui.ActionRow[BaseV2LayoutView] = discord.ui.ActionRow(btn)
        view.add_item(ComponentV2Factory.build_container(title="Test", action_rows=[row]))

        owner_inter = MagicMock(spec=discord.Interaction)
        owner_inter.user = SimpleNamespace(id=42)
        self.assertTrue(await view.interaction_check(owner_inter))

        stranger_inter = MagicMock(spec=discord.Interaction)
        stranger_inter.user = SimpleNamespace(id=99)
        stranger_inter.response.is_done.return_value = False
        stranger_inter.response.send_message = AsyncMock()
        self.assertFalse(await view.interaction_check(stranger_inter))
        stranger_inter.response.send_message.assert_awaited_once()
        kwargs = stranger_inter.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertIsInstance(kwargs["embed"], discord.Embed)

        msg = MagicMock(spec=discord.Message)
        msg.edit = AsyncMock()
        view.message = msg
        await view.on_timeout()
        self.assertTrue(btn.disabled)
        msg.edit.assert_awaited_once_with(view=view)

        msg2 = MagicMock(spec=discord.Message)
        msg2.edit = AsyncMock(
            side_effect=discord.NotFound(SimpleNamespace(status=404, reason="Gone"), "gone")
        )
        view.message = msg2
        await view.on_timeout()
