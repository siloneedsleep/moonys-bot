from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from bot.cogs.silo_zone import (
    PLAYGROUND_WEB_URL,
    SILO_DEFAULT_OWNER_ID,
    SILO_WEB_URL,
)
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    clamp_text,
    safe_emoji,
    sanitize_url,
)
from bot.utils.checks import MoonCog, guild_of, hybrid, member_of
from bot.utils.discord_io import api, attempt
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    from bot.main import Moonys

OVERVIEW_VALUE = "overview"


@dataclass(frozen=True, slots=True)
class ToolLink:
    label: str
    url: str
    emoji: str = ""


@dataclass(frozen=True, slots=True)
class ToolSpec:
    id: str
    name: str
    version: str
    platform: str
    short_description: str
    install_steps: tuple[str, ...]
    links: tuple[ToolLink, ...] = ()
    note: str = ""
    emoji: str = "🛠️"


def _build_playground_tool(*, is_owner: bool = False) -> ToolSpec:
    brand = "Silo Zone" if is_owner else "Playground"
    web_url = SILO_WEB_URL if is_owner else PLAYGROUND_WEB_URL
    cmd = "/silozone" if is_owner else "/playground"
    buy_cmd = "/buy silozone" if is_owner else "/buy playground"
    return ToolSpec(
        id="playground",
        name=brand,
        version="Cloud 24/7",
        platform="Web Moonys (mọi trình duyệt) · Chạy 24/7 trên máy chủ đám mây",
        short_description=(
            "Bộ công cụ Discord 24/7: AutoBadge Go Live Stream, cày Huy hiệu Thời gian chơi "
            "(Game Playtime) & Custom Presence hỗ trợ ảnh động GIF."
        ),
        install_steps=(
            f"Kích hoạt gói **{brand} Pass** (`20.000.000 MoonCoin` / 30 ngày, hỗ trợ cộng dồn) bằng lệnh `{cmd}`, `{buy_cmd}` hoặc mua trực tiếp trên Web.",
            f"Bấm nút **Mở {brand} Web** bên dưới và đăng nhập tài khoản Moonys của bạn.",
            "Thiết lập **Channel ID**, **AutoBadge Go Live**, **Game Playtime** hoặc **Custom Presence (GIF)** rồi bấm **Lưu & Đồng bộ** — hệ thống tự chạy 24/7 sau ~10–15 giây.",
        ),
        links=(
            ToolLink(
                label=f"Mở {brand} Web",
                url=web_url,
                emoji="🌐",
            ),
        ),
        note=(
            "Bot tự nhắn DM nhắc gia hạn trước 3 ngày hết hạn. "
            "Không cần treo máy cá nhân."
        ),
        emoji="📡",
    )


# Extensible catalog: appending a new ToolSpec automatically updates the total
# count, overview summary, Select Menu options, detail view, and URL buttons.
TOOLS_DATA: tuple[ToolSpec, ...] = (
    ToolSpec(
        id="silo_autoquest",
        name="Silo AutoQuest",
        version="v2.3.0",
        platform="Chỉ hỗ trợ trình duyệt **Microsoft Edge**",
        short_description=(
            "Tự động nhận, theo dõi và hoàn thành Discord Quest trực tiếp trên "
            "Discord Web (Miễn phí 100%, mã nguồn mở, không yêu cầu Token Discord)."
        ),
        install_steps=(
            "Mở trình duyệt **Microsoft Edge** và bấm nút **Cài trên Edge Store** bên dưới.",
            "Chọn **Tải về (Get)** → **Thêm tiện ích mở rộng** (cài 1 chạm, tự động cập nhật khi có bản mới).",
            "Truy cập `discord.com` trên **Microsoft Edge**, đăng nhập tài khoản và sử dụng trực tiếp.",
        ),
        links=(
            ToolLink(
                label="Cài trên Edge Store",
                url="https://microsoftedge.microsoft.com/addons/detail/silo-autoquest/phkcdfidjfikohinnnglhegdbhpjbgio",
                emoji="🧩",
            ),
            ToolLink(
                label="Mã nguồn (GitHub)",
                url="https://github.com/siloneedsleep/autoquest",
                emoji="💻",
            ),
        ),
        note="Hiện chỉ hỗ trợ trình duyệt Microsoft Edge.",
        emoji="🧩",
    ),
    _build_playground_tool(is_owner=False),
)


def tools_for_user(user_id: int) -> tuple[ToolSpec, ...]:
    if user_id == SILO_DEFAULT_OWNER_ID:
        return (TOOLS_DATA[0], _build_playground_tool(is_owner=True))
    return TOOLS_DATA


class ToolSelect(discord.ui.Select["ToolsView"]):
    def __init__(
        self,
        tools: Sequence[ToolSpec],
        current: str,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(
            placeholder=t(lang, "tools.select_placeholder"),
            min_values=1,
            max_values=1,
            options=self._build_options(tools, current, lang=lang),
        )

    @staticmethod
    def _build_options(
        tools: Sequence[ToolSpec],
        current: str,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> list[discord.SelectOption]:
        options: list[discord.SelectOption] = [
            discord.SelectOption(
                label=clamp_text(t(lang, "tools.overview_option_label"), 100),
                value=OVERVIEW_VALUE,
                description=clamp_text(t(lang, "tools.overview_option_desc"), 100),
                emoji="📋",
                default=current == OVERVIEW_VALUE,
            )
        ]
        # Reserve 1 slot for Overview so total options never exceed Discord's 25-option cap.
        for tool in tools[:24]:
            options.append(
                discord.SelectOption(
                    label=clamp_text(f"{tool.name} ({tool.version})", 100),
                    value=tool.id,
                    description=clamp_text(tool.short_description, 100),
                    emoji=safe_emoji(tool.emoji),
                    default=current == tool.id,
                )
            )
        return options

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, ToolsView)
        if interaction.message is not None:
            self.view.message = interaction.message
        selected = self.values[0]
        self.view.current = selected
        for option in self.options:
            option.default = option.value == selected
        self.view.rebuild()
        await api(
            "Chuyển trang công cụ",
            interaction.response.edit_message(view=self.view),
        )


class ToolsView(BaseV2LayoutView):
    def __init__(
        self,
        owner_id: int,
        tools: Sequence[ToolSpec],
        *,
        prefix: str = "m!",
        thumbnail_url: str | None = None,
        timeout: float = 120.0,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=owner_id, lang=lang, timeout=timeout)
        self.owner_id = owner_id
        self.tools: tuple[ToolSpec, ...] = tuple(tools)
        self._tool_map: dict[str, ToolSpec] = {tool.id: tool for tool in self.tools}
        self.prefix = prefix
        self.thumbnail_url = sanitize_url(thumbnail_url)
        self.current: str = OVERVIEW_VALUE
        self.select = ToolSelect(self.tools, self.current, lang=lang)
        self.rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        embed = EmbedFactory.build(
            t(self.lang, "errors.action_unavailable"),
            t(self.lang, "tools.owner_only"),
            Tone.WARN,
            lang=self.lang,
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            pass
        return False

    async def on_timeout(self) -> None:
        if self.done:
            return
        # Disable only the Select Menu on timeout; keep URL Link Buttons clickable.
        self.select.disabled = True
        for child in self.walk_children():
            if isinstance(child, discord.ui.Select) or (
                isinstance(child, discord.ui.Button)
                and child.style != discord.ButtonStyle.link
            ):
                child.disabled = True
        if self.message is not None:
            await attempt("Khóa menu công cụ đã hết hạn", self.message.edit(view=self))
        elif self.interaction is not None:
            await attempt(
                "Khóa menu công cụ đã hết hạn",
                self.interaction.edit_original_response(view=self),
            )

    def _build_overview_sections(self) -> tuple[str, str, list[str]]:
        count = len(self.tools)
        title = t(self.lang, "tools.overview_title")
        subtitle = t(self.lang, "tools.count_subtitle", count=count)
        sections: list[str] = []
        if self.tools:
            lines = [
                f"{tool.emoji} **{tool.name}** `{tool.version}`\n"
                f"• {tool.short_description}"
                for tool in self.tools
            ]
            sections.append("\n\n".join(lines))
        else:
            sections.append(t(self.lang, "tools.empty_catalog"))
        sections.append(t(self.lang, "tools.overview_hint"))
        return title, subtitle, sections

    def _build_detail_sections(
        self, tool: ToolSpec
    ) -> tuple[str, str, list[str], list[discord.ui.Button[Any]]]:
        title = f"{tool.emoji} {tool.name}"
        subtitle = t(self.lang, "tools.detail_subtitle", version=tool.version)
        meta_block = "\n".join(
            [
                f"• **{t(self.lang, 'tools.field_version')}:** `{tool.version}`",
                f"• **{t(self.lang, 'tools.field_platform')}:** {tool.platform}",
                f"• **{t(self.lang, 'tools.field_description')}:** {tool.short_description}",
            ]
        )
        steps_lines = [
            f"{idx}. {step}" for idx, step in enumerate(tool.install_steps, start=1)
        ]
        install_block = f"**{t(self.lang, 'tools.field_install')}**\n" + "\n".join(
            steps_lines
        )
        if tool.note:
            install_block += f"\n\n*({t(self.lang, 'tools.note_prefix')}: {tool.note})*"

        buttons: list[discord.ui.Button[Any]] = []
        for link in tool.links[:5]:
            clean_url = sanitize_url(link.url)
            if not clean_url:
                continue
            buttons.append(
                discord.ui.Button(
                    label=clamp_text(link.label, 80),
                    url=clean_url,
                    style=discord.ButtonStyle.link,
                    emoji=safe_emoji(link.emoji),
                )
            )
        return title, subtitle, [meta_block, install_block], buttons

    def rebuild(self) -> None:
        self.clear_items()
        rows: list[discord.ui.ActionRow[Any]] = [discord.ui.ActionRow(self.select)]
        tool = self._tool_map.get(self.current)
        if tool is None:
            title, subtitle, sections = self._build_overview_sections()
        else:
            title, subtitle, sections, link_buttons = self._build_detail_sections(tool)
            if link_buttons:
                rows.append(discord.ui.ActionRow(*link_buttons))

        self.add_item(
            ComponentV2Factory.build_container(
                title=title,
                subtitle=subtitle,
                sections=sections,
                thumbnail_url=self.thumbnail_url,
                action_rows=rows,
                accent_color=V2Palette.BRAND,
                footer_text=t(self.lang, "tools.footer", prefix=self.prefix),
            )
        )


class Tools(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        self.bot = bot

    def _bot_avatar_url(self) -> str | None:
        user = self.bot.user
        return user.display_avatar.url if user is not None else None

    @hybrid(name="tool", aliases=["tools"])
    async def tool_command(self, ctx: commands.Context) -> None:
        """Xem danh sách công cụ hỗ trợ của Moonys và hướng dẫn tự cài đặt."""
        guild = guild_of(ctx)
        member = member_of(ctx)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        prefix = self.bot.settings.prefix

        view = ToolsView(
            member.id,
            tools_for_user(member.id),
            prefix=prefix,
            thumbnail_url=self._bot_avatar_url(),
            timeout=120.0,
            lang=lang,
        )
        message = await api("Gửi danh sách công cụ", ctx.send(view=view))
        view.message = message


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Tools(bot))
