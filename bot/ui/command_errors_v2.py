from __future__ import annotations

import logging
from typing import Any

import discord
from discord.ext import commands

from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory, V2Palette
from bot.utils.discord_io import Problem, RankDenied, lang_of
from bot.utils.i18n import t

log = logging.getLogger(__name__)

MEMBER_V2_COMMANDS = frozenset(
    {
        "booster",
        "boosters",
        "rank",
        "rankcard",
        "levels",
        "levelconfig",
        "leveladmin",
        "voiceai",
        "noi",
        "askvoice",
        "geminikeys",
        "winter",
        "giftbox",
        "snowball",
        "snowman",
        "wintertop",
        "winterconfig",
        "wintershop",
        "secretsanta",
        "quests",
        "report",
        "baucua",
        "lixi",
        "gieoque",
        "tettop",
        "tetconfig",
        "miniapp",
        "voan",
        "gacha",
        "inventory",
        "use",
        "gachaconfig",
    }
)


async def member_command_error(target: commands.Context[Any] | discord.Interaction, error: Exception) -> None:
    original = getattr(error, "original", error)
    lang = await lang_of(target)
    title = t(lang, "errors.action_unavailable")
    if isinstance(original, RankDenied):
        title, body = original.render_title(lang), original.render_body(lang)
    elif isinstance(original, Problem):
        body = original.render(lang)
    elif isinstance(original, commands.CommandOnCooldown):
        body = t(lang, "errors.cooldown", seconds=f"{original.retry_after:.0f}")
    elif isinstance(original, commands.MissingRequiredArgument):
        body = t(lang, "errors.missing_arg", param=original.param.name)
    elif isinstance(original, (commands.UserInputError, discord.app_commands.TransformerError)):
        body = t(lang, "errors.bad_input", detail=discord.utils.escape_mentions(str(original)))
    elif isinstance(original, (commands.CheckFailure, discord.app_commands.CheckFailure)):
        body = t(lang, "errors.no_access")
    else:
        log.error("Unhandled member command error", exc_info=(type(original), original, original.__traceback__))
        body = t(lang, "errors.unhandled")
    view = ComponentV2Factory.build_card(title=title, sections=[body], accent_color=V2Palette.DANGER)
    await ComponentV2Factory.send_v2(target, view, private=True, allowed_mentions=discord.AllowedMentions.none())


async def announcement_command_error(
    target: commands.Context[Any] | discord.Interaction,
    error: Exception,
    root: str,
) -> None:
    original = getattr(error, "original", error)
    if isinstance(original, (commands.CheckFailure, discord.app_commands.CheckFailure)):
        message = "Chỉ Owner BOT được thực hiện thao tác này." if root == "update" else "Chỉ chủ server hoặc Owner BOT được thực hiện thao tác này."
    elif isinstance(original, commands.MissingRequiredArgument):
        message = f"Thiếu tham số bắt buộc: `{original.param.name}`."
    elif isinstance(original, (commands.BadArgument, discord.app_commands.TransformerError)):
        message = "Tham số không hợp lệ. Hãy kiểm tra cú pháp và thử lại."
    elif isinstance(original, Problem):
        message = str(original)
    else:
        message = "Không thể hoàn tất thao tác. Hãy kiểm tra quyền bot và thử lại."
    view = ComponentV2Factory.build_card(title="🌙 Cập nhật" if root == "update" else "🗳️ Bình chọn",
        sections=[message], accent_color=V2Palette.DANGER)
    private = isinstance(target, discord.Interaction) or bool(getattr(target, "interaction", None))
    await ComponentV2Factory.send_v2(target, view, private=private, allowed_mentions=discord.AllowedMentions.none())


class LockedV2LayoutView(BaseV2LayoutView):
    """Retain the invoker lock while responding with a V2 card."""

    def __init__(self, author_id: int, root: str) -> None:
        super().__init__(author_id=author_id, timeout=600)
        self.root = root

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        view = ComponentV2Factory.build_card(title="Không thể thao tác", sections=["Chỉ người mở bảng mới được sử dụng nút này."], accent_color=V2Palette.WARNING)
        if interaction.response.is_done():
            await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        else:
            await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        return False

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await announcement_command_error(interaction, error, self.root)


def locked_launcher(title: str, description: str, button: discord.ui.Button[Any], author_id: int, *, root: str) -> LockedV2LayoutView:
    view = LockedV2LayoutView(author_id, root)
    view.add_item(ComponentV2Factory.build_container(title=title, sections=[description], action_rows=[discord.ui.ActionRow(button)]))
    return view
