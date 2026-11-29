from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Literal, Self, cast

import discord

from bot.database.models import TicketCategoryItem, TicketConfig, TicketRecord
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
    sanitize_url,
)

if TYPE_CHECKING:
    from bot.cogs.ticket import Ticket

BUTTON_STYLES: dict[str, discord.ButtonStyle] = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}


async def ticket_notice(
    interaction: discord.Interaction,
    text: str,
    *,
    tone: V2Palette = V2Palette.BRAND,
) -> None:
    view = ComponentV2Factory.build_card(
        title="🎫 Hỗ trợ Ticket",
        sections=[text],
        accent_color=tone,
    )
    if interaction.response.is_done():
        await interaction.followup.send(
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await interaction.response.send_message(
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def find_category(cfg: TicketConfig, category_key: str) -> TicketCategoryItem | None:
    norm = category_key.strip().lower()
    return next((cat for cat in cfg.categories if cat.key.lower() == norm), None)


class TicketOpenSelect(
    discord.ui.DynamicItem[discord.ui.Select],
    template=r"tkt_sel:(?P<guild_id>\d+)",
):
    def __init__(
        self,
        guild_id: int,
        categories: list[TicketCategoryItem] | None = None,
        *,
        item: discord.ui.Select[Any] | None = None,
    ) -> None:
        if item is not None:
            select = item
        else:
            options = [
                discord.SelectOption(
                    label=(cat.label or cat.key)[:100],
                    value=cat.key[:100],
                    description=(cat.description or "")[:100] or None,
                    emoji=cat.emoji,
                )
                for cat in (categories or [])[:25]
            ] or [discord.SelectOption(label="Hỗ trợ chung", value="support", emoji="🛠️")]
            select = discord.ui.Select(
                custom_id=f"tkt_sel:{guild_id}",
                placeholder="📩 Chọn danh mục cần hỗ trợ…",
                min_values=1,
                max_values=1,
                options=options,
            )
        super().__init__(select)
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(
            int(match["guild_id"]),
            item=cast(discord.ui.Select[Any], item),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = cast("Ticket | None", interaction.client.get_cog("Ticket"))  # type: ignore[attr-defined]
        if cog is None:
            await ticket_notice(
                interaction,
                "Hệ thống Ticket hiện không khả dụng.",
                tone=V2Palette.DANGER,
            )
            return
        selected = self.item.values[0] if self.item.values else ""
        await cog.open_category_modal(interaction, self.guild_id, selected)


class TicketButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tkt_(?P<action>cat|claim|unclaim|close|confirm|cancel|reopen|delete):(?P<target>[a-z0-9_-]+)",
):
    def __init__(
        self,
        action: str,
        target: str,
        label: str = "Ticket",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        emoji: str | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=label[:80],
                emoji=emoji,
                style=style,
                custom_id=f"tkt_{action}:{target}",
            )
        )
        self.action = action
        self.target = target

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(match["action"], match["target"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = cast("Ticket | None", interaction.client.get_cog("Ticket"))  # type: ignore[attr-defined]
        if cog is None:
            await ticket_notice(
                interaction,
                "Hệ thống Ticket hiện không khả dụng.",
                tone=V2Palette.DANGER,
            )
            return
        await cog.handle_button(interaction, self.action, self.target)


class TicketRateButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tkt_rate:(?P<guild_id>\d+):(?P<ticket_id>[a-f0-9]{10}):(?P<stars>[1-5])",
):
    def __init__(self, guild_id: int, ticket_id: str, stars: int) -> None:
        super().__init__(
            discord.ui.Button(
                label=f"{stars}⭐",
                style=(
                    discord.ButtonStyle.success
                    if stars >= 4
                    else discord.ButtonStyle.secondary
                ),
                custom_id=f"tkt_rate:{guild_id}:{ticket_id}:{stars}",
            )
        )
        self.guild_id = guild_id
        self.ticket_id = ticket_id
        self.stars = stars

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(
            int(match["guild_id"]),
            match["ticket_id"],
            int(match["stars"]),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = cast("Ticket | None", interaction.client.get_cog("Ticket"))  # type: ignore[attr-defined]
        if cog is None:
            await ticket_notice(
                interaction,
                "Hệ thống đánh giá hiện không khả dụng.",
                tone=V2Palette.DANGER,
            )
            return
        await cog.handle_rating(interaction, self.guild_id, self.ticket_id, self.stars)


class TicketCreateModal(discord.ui.Modal):
    def __init__(self, cog: Ticket, category: TicketCategoryItem) -> None:
        super().__init__(
            title=f"Mở Ticket • {category.label}"[:45],
            timeout=300,
        )
        self.cog = cog
        self.category = category
        self.subject_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label=category.modal_question_1[:45],
            placeholder="Nhập tóm tắt ngắn gọn vấn đề của bạn...",
            min_length=3,
            max_length=120,
            required=True,
        )
        self.details_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label=category.modal_question_2[:45],
            placeholder="Mô tả chi tiết kèm ID, thời gian hoặc bằng chứng (nếu có)...",
            style=discord.TextStyle.paragraph,
            min_length=5,
            max_length=1500,
            required=True,
        )
        self.add_item(self.subject_input)
        self.add_item(self.details_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.create_ticket_from_modal(
            interaction,
            self.category.key,
            str(self.subject_input).strip(),
            str(self.details_input).strip(),
        )

    async def on_error(  # type: ignore[override]
        self, interaction: discord.Interaction, error: Exception
    ) -> None:
        await ticket_notice(
            interaction,
            "Không thể tạo Ticket lúc này. Vui lòng thử lại sau.",
            tone=V2Palette.DANGER,
        )


def ticket_panel_view(cfg: TicketConfig, guild: discord.Guild) -> BaseV2LayoutView:
    thumb = (
        guild_icon_url(guild)
        if cfg.panel_thumbnail_url == "server"
        else sanitize_url(cfg.panel_thumbnail_url)
    )
    categories_text = "\n".join(
        f"▸ {cat.emoji + ' ' if cat.emoji else ''}**{cat.label}** — {cat.description}"
        for cat in cfg.categories
    )
    rows: list[discord.ui.ActionRow[Any]] = []
    if cfg.panel_ui_style == "buttons":
        buttons = [
            TicketButton(
                "cat",
                cat.key,
                label=cat.label,
                emoji=cat.emoji,
                style=BUTTON_STYLES.get(cat.button_style, discord.ButtonStyle.secondary),
            )
            for cat in cfg.categories[:15]
        ]
        rows = [
            discord.ui.ActionRow(*buttons[i : i + 5])
            for i in range(0, len(buttons), 5)
        ]
    else:
        rows = [discord.ui.ActionRow(TicketOpenSelect(guild.id, cfg.categories))]

    sections = [cfg.panel_description]
    if categories_text:
        sections.append(f"**📋 Các danh mục hỗ trợ:**\n{categories_text}")
    return ComponentV2Factory.build_card(
        title=cfg.panel_title,
        sections=sections,
        thumbnail_url=thumb,
        banner_url=sanitize_url(cfg.panel_banner_url),
        accent_color=cfg.panel_accent_color,
        action_rows=rows,
        footer_text=f"Giới hạn tối đa {cfg.max_open_per_user} Ticket đang mở • {guild.name}",
        brand="Moonys Ticket",
        timeout=None,
    )


def ticket_control_view(
    ticket: TicketRecord,
    category: TicketCategoryItem | None,
    *,
    guild: discord.Guild | None = None,
) -> BaseV2LayoutView:
    cat_label = (
        f"{category.emoji + ' ' if category and category.emoji else ''}{category.label}"
        if category is not None
        else ticket.category_key
    )
    is_open = ticket.status == "open"
    status_badge = "🟢 Đang mở" if is_open else "🔒 Đã đóng"
    claimed_text = (
        f"<@{ticket.claimed_by_id}>" if ticket.claimed_by_id else "*Chưa có người nhận*"
    )
    meta = (
        f"• **Người mở:** <@{ticket.opener_id}> (`{ticket.opener_id}`)\n"
        f"• **Danh mục:** {cat_label}\n"
        f"• **Trạng thái:** {status_badge} • **Staff tiếp nhận:** {claimed_text}\n"
        f"• **Tạo lúc:** <t:{int(ticket.created_at)}:F> (<t:{int(ticket.created_at)}:R>)"
    )
    content = (
        f"**📌 Tiêu đề:** {ticket.subject}\n"
        f"**📝 Chi tiết:**\n>>> {ticket.details}"
    )
    sections = [meta, content]
    if category is not None and category.welcome_message:
        sections.append(category.welcome_message)
    if not is_open:
        closer = f"<@{ticket.closed_by_id}>" if ticket.closed_by_id else "Hệ thống"
        reason = ticket.close_reason or "Đã hoàn tất hỗ trợ"
        sections.append(f"🔒 **Đóng bởi:** {closer}\n• **Lý do:** {reason}")

    rows: list[discord.ui.ActionRow[Any]] = []
    if is_open:
        staff_btn = (
            TicketButton(
                "unclaim",
                ticket.ticket_id,
                label="↩️ Nhả xử lý",
                style=discord.ButtonStyle.secondary,
            )
            if ticket.claimed_by_id
            else TicketButton(
                "claim",
                ticket.ticket_id,
                label="🙋 Nhận xử lý",
                style=discord.ButtonStyle.success,
            )
        )
        close_btn = TicketButton(
            "close",
            ticket.ticket_id,
            label="🔒 Đóng Ticket",
            style=discord.ButtonStyle.danger,
        )
        rows.append(discord.ui.ActionRow(staff_btn, close_btn))
    elif ticket.status == "closed":
        rows.append(
            discord.ui.ActionRow(
                TicketButton(
                    "reopen",
                    ticket.ticket_id,
                    label="🔓 Mở lại",
                    style=discord.ButtonStyle.success,
                ),
                TicketButton(
                    "delete",
                    ticket.ticket_id,
                    label="🗑️ Xóa kênh",
                    style=discord.ButtonStyle.danger,
                ),
            )
        )

    return ComponentV2Factory.build_card(
        title=f"🎫 Ticket #{ticket.ticket_number:04d} • {cat_label}",
        sections=sections,
        thumbnail_url=guild_icon_url(guild) if guild is not None else None,
        accent_color=V2Palette.BRAND if is_open else V2Palette.SLATE,
        action_rows=rows,
        footer_text=f"Mã Ticket: {ticket.ticket_id}",
        brand="Moonys Support",
        timeout=None,
    )


def ticket_close_confirm_view(ticket_id: str) -> BaseV2LayoutView:
    row: discord.ui.ActionRow[Any] = discord.ui.ActionRow(
        TicketButton(
            "confirm",
            ticket_id,
            label="✅ Xác nhận đóng Ticket",
            style=discord.ButtonStyle.danger,
        ),
        TicketButton(
            "cancel",
            ticket_id,
            label="✖️ Giữ lại",
            style=discord.ButtonStyle.secondary,
        ),
    )
    return ComponentV2Factory.build_card(
        title="🔒 Xác nhận đóng Ticket",
        sections=[
            (
                "Bạn có chắc chắn muốn đóng Ticket này không?\n"
                "Hệ thống sẽ xuất bản lưu trữ **HTML Dark Mode** gửi về kênh Nhật ký & DM cho bạn."
            )
        ],
        accent_color=V2Palette.WARNING,
        action_rows=[row],
        timeout=None,
    )


def ticket_dm_rating_view(
    guild_name: str,
    ticket: TicketRecord,
    *,
    rated: int | None = None,
) -> BaseV2LayoutView:
    handler = f"<@{ticket.claimed_by_id}>" if ticket.claimed_by_id else "*Đội ngũ Staff*"
    closer = f"<@{ticket.closed_by_id}>" if ticket.closed_by_id else "*Hệ thống*"
    summary = (
        f"Ticket **#{ticket.ticket_number:04d}** tại **{guild_name}** đã được đóng.\n"
        f"• **Tiêu đề:** {ticket.subject}\n"
        f"• **Staff tiếp nhận:** {handler}\n"
        f"• **Người đóng:** {closer}\n"
        f"• **Lý do:** {ticket.close_reason or 'Đã hoàn tất hỗ trợ'}\n"
        f"• **Bản lưu HTML:** Đính kèm bên dưới tin nhắn này."
    )
    rows: list[discord.ui.ActionRow[Any]] = []
    if rated is None:
        summary += "\n\n⭐ **Hãy đánh giá chất lượng hỗ trợ của Staff (1–5 sao):**"
        rows.append(
            discord.ui.ActionRow(
                *(
                    TicketRateButton(ticket.guild_id, ticket.ticket_id, stars)
                    for stars in range(1, 6)
                )
            )
        )
    else:
        summary += f"\n\n✅ **Cảm ơn bạn đã đánh giá:** {'⭐' * rated} (`{rated}/5`)"
    return ComponentV2Factory.build_card(
        title=f"🎫 Biên bản Ticket #{ticket.ticket_number:04d}",
        sections=[summary],
        accent_color=V2Palette.SUCCESS if rated else V2Palette.BRAND,
        action_rows=rows,
        footer_text=f"Mã Ticket: {ticket.ticket_id}",
        brand=guild_name,
        timeout=None,
    )


class SetupChannelPicker(discord.ui.ChannelSelect["TicketSetupView"]):
    def __init__(self, target: Literal["category", "log"]) -> None:
        self.target = target
        channel_types = (
            [discord.ChannelType.category]
            if target == "category"
            else [discord.ChannelType.text]
        )
        placeholder = (
            "📁 Chọn Category chứa kênh Ticket..."
            if target == "category"
            else "📜 Chọn kênh lưu HTML Transcript..."
        )
        super().__init__(placeholder=placeholder, channel_types=channel_types)

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        view = self.view
        if not await view.authorized(interaction):
            return
        async with view.bot.locks.for_key(("ticket-config", view.guild.id)):
            cfg = await view.bot.db.get_ticket_config(view.guild.id)
            chosen_id = self.values[0].id
            if self.target == "category":
                cfg.category_id = chosen_id
            else:
                cfg.log_channel_id = chosen_id
            await view.bot.db.upsert_ticket_config(cfg)
            await view.build()
            await interaction.response.edit_message(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )


class SetupStaffRoles(discord.ui.RoleSelect["TicketSetupView"]):
    def __init__(self) -> None:
        super().__init__(
            placeholder="🛡️ Chọn các Role Staff được quyền xem & xử lý Ticket...",
            min_values=0,
            max_values=10,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        view = self.view
        if not await view.authorized(interaction):
            return
        if any(role.id == view.guild.id for role in self.values):
            await ticket_notice(
                interaction,
                "Không thể chọn `@everyone` làm Role Staff Ticket.",
                tone=V2Palette.DANGER,
            )
            return
        async with view.bot.locks.for_key(("ticket-config", view.guild.id)):
            cfg = await view.bot.db.get_ticket_config(view.guild.id)
            cfg.staff_role_ids = [role.id for role in self.values]
            await view.bot.db.upsert_ticket_config(cfg)
            await view.build()
            await interaction.response.edit_message(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )


class TicketAppearanceModal(discord.ui.Modal, title="Tùy chỉnh bảng Ticket"):
    def __init__(self, view: TicketSetupView, cfg: TicketConfig) -> None:
        super().__init__(timeout=300)
        self.parent_view = view
        self.title_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Tiêu đề bảng Ticket",
            default=cfg.panel_title[:200],
            max_length=200,
            required=True,
        )
        self.desc_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Mô tả bảng Ticket",
            default=cfg.panel_description[:1500],
            style=discord.TextStyle.paragraph,
            max_length=1500,
            required=True,
        )
        self.limit_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Số Ticket tối đa mỗi người (1–5)",
            default=str(cfg.max_open_per_user),
            max_length=2,
            required=True,
        )
        self.color_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Màu viền Hex (VD: C8B6FF)",
            default=f"{cfg.panel_accent_color:06X}",
            max_length=7,
            required=True,
        )
        self.banner_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Banner URL (tùy chọn)",
            default=cfg.panel_banner_url or "",
            max_length=500,
            required=False,
        )
        for item in (
            self.title_input,
            self.desc_input,
            self.limit_input,
            self.color_input,
            self.banner_input,
        ):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self.parent_view
        if not await view.authorized(interaction):
            return
        title = str(self.title_input).strip()
        desc = str(self.desc_input).strip()
        color_raw = str(self.color_input).strip().lstrip("#")
        banner = str(self.banner_input).strip()
        try:
            limit = int(str(self.limit_input).strip())
            if (
                not title
                or not desc
                or not 1 <= limit <= 5
                or not re.fullmatch(r"[0-9a-fA-F]{6}", color_raw)
                or (banner and not sanitize_url(banner))
            ):
                raise ValueError
        except ValueError:
            await ticket_notice(
                interaction,
                "Thông số không hợp lệ (giới hạn 1–5 Ticket, mã màu 6 ký tự hex, Banner URL http/https).",
                tone=V2Palette.DANGER,
            )
            return
        async with view.bot.locks.for_key(("ticket-config", view.guild.id)):
            cfg = await view.bot.db.get_ticket_config(view.guild.id)
            cfg.panel_title = title
            cfg.panel_description = desc
            cfg.max_open_per_user = limit
            cfg.panel_accent_color = int(color_raw, 16)
            cfg.panel_banner_url = banner or None
            await view.bot.db.upsert_ticket_config(cfg)
            await view.build()
            await interaction.response.edit_message(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )


class TicketSetupAction(discord.ui.Button["TicketSetupView"]):
    def __init__(
        self,
        action: str,
        label: str,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    ) -> None:
        super().__init__(label=label, style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        view = self.view
        if not await view.authorized(interaction):
            return
        if self.action == "edit":
            cfg = await view.bot.db.get_ticket_config(view.guild.id)
            await interaction.response.send_modal(TicketAppearanceModal(view, cfg))
            return
        await interaction.response.defer()
        async with view.bot.locks.for_key(("ticket-config", view.guild.id)):
            cfg = await view.bot.db.get_ticket_config(view.guild.id)
            if self.action == "enabled":
                cfg.enabled = not cfg.enabled
                await view.bot.db.upsert_ticket_config(cfg)
            elif self.action == "style":
                cfg.panel_ui_style = (
                    "buttons" if cfg.panel_ui_style == "select" else "select"
                )
                await view.bot.db.upsert_ticket_config(cfg)
            elif self.action == "publish":
                target = interaction.channel
                if not isinstance(target, discord.TextChannel):
                    await ticket_notice(
                        interaction,
                        "Hãy dùng nút này trong một kênh văn bản để đăng bảng Ticket.",
                        tone=V2Palette.DANGER,
                    )
                    return
                await view.cog.publish_panel(view.guild, cfg, target)
            await view.build()
            await interaction.edit_original_response(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )


class TicketSetupView(BaseV2LayoutView):
    def __init__(self, cog: Ticket, guild: discord.Guild, actor_id: int) -> None:
        super().__init__(author_id=actor_id, timeout=600)
        self.cog = cog
        self.bot = cog.bot
        self.guild = guild
        self.config = TicketConfig(guild.id)

    async def authorized(self, interaction: discord.Interaction) -> bool:
        from bot.utils.checks import is_owner_equivalent

        if interaction.user.id != self.author_id or not await is_owner_equivalent(
            self.bot, self.guild, interaction.user
        ):
            await ticket_notice(
                interaction,
                "Chỉ Chủ Server hoặc Owner BOT đã mở bảng thiết lập này mới được thao tác.",
                tone=V2Palette.DANGER,
            )
            return False
        return True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.authorized(interaction)

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]
    ) -> None:
        await ticket_notice(
            interaction,
            "Không thể cập nhật cấu hình Ticket. Hãy kiểm tra quyền của bot.",
            tone=V2Palette.DANGER,
        )

    async def build(self) -> None:
        self.config = await self.bot.db.get_ticket_config(self.guild.id)
        cfg = self.config
        cat = f"<#{cfg.category_id}>" if cfg.category_id else "*Chưa chọn*"
        log_ch = f"<#{cfg.log_channel_id}>" if cfg.log_channel_id else "*Chưa chọn*"
        panel_ch = f"<#{cfg.panel_channel_id}>" if cfg.panel_channel_id else "*Chưa đăng*"
        roles = ", ".join(f"<@&{rid}>" for rid in cfg.staff_role_ids) or "*Chưa chọn*"
        summary = (
            f"{'🟢 **ĐANG BẬT**' if cfg.enabled else '🔴 **ĐANG TẮT**'} • "
            f"Kiểu bảng: `{cfg.panel_ui_style}` • Giới hạn: `{cfg.max_open_per_user}/người`\n"
            f"• **Category mở Ticket:** {cat}\n"
            f"• **Kênh Log HTML:** {log_ch} • **Bảng Ticket:** {panel_ch}\n"
            f"• **Role Staff:** {roles}\n"
            f"• **Số Ticket đã tạo:** `{cfg.ticket_counter:,}`"
        )
        rows: list[discord.ui.ActionRow[Any]] = [
            discord.ui.ActionRow(SetupChannelPicker("category")),
            discord.ui.ActionRow(SetupChannelPicker("log")),
            discord.ui.ActionRow(SetupStaffRoles()),
            discord.ui.ActionRow(
                TicketSetupAction("enabled", "🔘 Bật / Tắt"),
                TicketSetupAction("style", "🔀 Kiểu Select / Nút"),
                TicketSetupAction("edit", "✏️ Sửa giao diện"),
                TicketSetupAction(
                    "publish", "🚀 Đăng bảng tại đây", discord.ButtonStyle.success
                ),
            ),
        ]
        self.clear_items()
        self.add_item(
            ComponentV2Factory.build_container(
                title="🎫 CẤU HÌNH HỆ THỐNG TICKET",
                sections=[summary],
                thumbnail_url=guild_icon_url(self.guild),
                action_rows=rows,
                accent_color=V2Palette.BRAND,
                brand=self.guild.name,
            )
        )
