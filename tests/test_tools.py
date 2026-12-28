from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from bot.cogs.help import CORE_CATEGORIES
from bot.cogs.tools import (
    OVERVIEW_VALUE,
    TOOLS_DATA,
    ToolLink,
    ToolSpec,
    ToolsView,
)
from bot.ui.v2_factory import extract_v2_text


def _url_buttons(view: ToolsView) -> list[discord.ui.Button]:
    return [
        child
        for child in view.walk_children()
        if isinstance(child, discord.ui.Button) and child.style == discord.ButtonStyle.link
    ]


def _make_interaction(user_id: int) -> SimpleNamespace:
    response = SimpleNamespace(
        is_done=lambda: False,
        edit_message=AsyncMock(),
        send_message=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(edit=AsyncMock()),
        response=response,
        followup=followup,
    )


class ToolsCommandTests(unittest.IsolatedAsyncioTestCase):
    def test_help_contains_tools_category(self) -> None:
        keys = [spec.key for spec in CORE_CATEGORIES]
        self.assertIn("tools", keys)
        tools_spec = next(spec for spec in CORE_CATEGORIES if spec.key == "tools")
        self.assertIn("Tools", tools_spec.cogs)

    def test_overview_renders_count_and_no_link_buttons(self) -> None:
        view = ToolsView(owner_id=1001, tools=TOOLS_DATA, prefix="m!", lang="vi")
        text = extract_v2_text(view)
        self.assertIn("Moonys Tools", text)
        self.assertIn(f"Hiện có: {len(TOOLS_DATA)} công cụ", text)
        self.assertIn("Silo AutoQuest", text)
        self.assertIn("Playground", text)
        self.assertEqual(len(_url_buttons(view)), 0)
        option_values = [opt.value for opt in view.select.options]
        self.assertEqual(option_values, [OVERVIEW_VALUE, "silo_autoquest", "playground"])

    async def test_select_playground_shows_playground_details_and_link(self) -> None:
        view = ToolsView(owner_id=1001, tools=TOOLS_DATA, prefix="m!", lang="vi")
        interaction = _make_interaction(1001)

        view.select._values = ["playground"]
        await view.select.callback(interaction)  # type: ignore[arg-type]

        detail_text = extract_v2_text(view)
        self.assertIn("Playground", detail_text)
        self.assertIn("Playground Pass", detail_text)
        self.assertIn("/playground", detail_text)
        self.assertNotIn("Silo Zone", detail_text)

        links = _url_buttons(view)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].label, "Mở Playground Web")
        self.assertIn("/moonys/playground", links[0].url or "")

    async def test_select_tool_shows_details_and_links_then_returns_to_overview(self) -> None:
        view = ToolsView(owner_id=1001, tools=TOOLS_DATA, prefix="m!", lang="vi")
        interaction = _make_interaction(1001)

        # Simulate selecting Silo AutoQuest
        view.select._values = ["silo_autoquest"]
        await view.select.callback(interaction)  # type: ignore[arg-type]

        interaction.response.edit_message.assert_awaited_once()
        detail_text = extract_v2_text(view)
        self.assertIn("Silo AutoQuest", detail_text)
        self.assertIn("v2.3.0", detail_text)
        self.assertIn("Microsoft Edge", detail_text)
        self.assertIn("Hướng dẫn tự cài đặt", detail_text)

        links = _url_buttons(view)
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0].label, "Cài trên Edge Store")
        self.assertEqual(
            links[0].url,
            "https://microsoftedge.microsoft.com/addons/detail/silo-autoquest/phkcdfidjfikohinnnglhegdbhpjbgio",
        )
        self.assertEqual(links[1].label, "Mã nguồn (GitHub)")
        self.assertEqual(links[1].url, "https://github.com/siloneedsleep/autoquest")

        # Return to Overview -> URL buttons hidden again
        view.select._values = [OVERVIEW_VALUE]
        await view.select.callback(interaction)  # type: ignore[arg-type]
        self.assertEqual(len(_url_buttons(view)), 0)
        self.assertIn(f"Hiện có: {len(TOOLS_DATA)} công cụ", extract_v2_text(view))

    async def test_non_owner_interaction_rejected_ephemerally(self) -> None:
        view = ToolsView(owner_id=1001, tools=TOOLS_DATA, prefix="m!", lang="vi")
        stranger_interaction = _make_interaction(9999)

        allowed = await view.interaction_check(stranger_interaction)  # type: ignore[arg-type]
        self.assertFalse(allowed)
        stranger_interaction.response.send_message.assert_awaited_once()
        _, kwargs = stranger_interaction.response.send_message.call_args
        self.assertTrue(kwargs.get("ephemeral"))

    async def test_timeout_disables_select_but_keeps_link_buttons_enabled(self) -> None:
        view = ToolsView(owner_id=1001, tools=TOOLS_DATA, prefix="m!", lang="vi")
        fake_message = SimpleNamespace(edit=AsyncMock())
        view.message = fake_message  # type: ignore[assignment]

        view.current = "silo_autoquest"
        view.rebuild()
        self.assertEqual(len(_url_buttons(view)), 2)

        await view.on_timeout()
        self.assertTrue(view.select.disabled)
        for btn in _url_buttons(view):
            self.assertFalse(btn.disabled)
        fake_message.edit.assert_awaited_once_with(view=view)

    def test_extensible_catalog_auto_updates_count_and_select_options(self) -> None:
        extra_tools = (
            *TOOLS_DATA,
            ToolSpec(
                id="demo_tool_2",
                name="Demo Tool 2",
                version="v1.0.0",
                platform="Windows",
                short_description="Công cụ mở rộng số 2.",
                install_steps=("Tải về và chạy.",),
                links=(ToolLink(label="GitHub", url="https://github.com/example/demo2"),),
            ),
            ToolSpec(
                id="demo_tool_3",
                name="Demo Tool 3",
                version="v1.2.0",
                platform="Web",
                short_description="Công cụ mở rộng số 3.",
                install_steps=("Mở trình duyệt.",),
            ),
        )
        view = ToolsView(owner_id=1001, tools=extra_tools, prefix="m!", lang="vi")
        text = extract_v2_text(view)
        self.assertIn(f"Hiện có: {len(extra_tools)} công cụ", text)
        self.assertEqual(
            [opt.value for opt in view.select.options],
            [OVERVIEW_VALUE, "silo_autoquest", "playground", "demo_tool_2", "demo_tool_3"],
        )


if __name__ == "__main__":
    unittest.main()
