from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

import discord

from bot.database.models import GuildConfig
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
)
from bot.utils.discord_io import Problem
from bot.utils.i18n import t

if TYPE_CHECKING:
    from bot.main import Moonys


def build_static_v2_notice(
    text: str, accent_color: int = int(V2Palette.SUCCESS)
) -> discord.ui.LayoutView:
    """Return a non-interactive ``LayoutView`` wrapping *text* in a ``Container``.

    Use this instead of ``content=`` when editing messages originally sent with
    ``IS_COMPONENTS_V2`` flag — Discord rejects ``content=`` on such messages.
    """
    view = discord.ui.LayoutView(timeout=None)
    container: discord.ui.Container[Any] = discord.ui.Container(
        accent_color=accent_color,
    )
    container.add_item(discord.ui.TextDisplay(text))
    view.add_item(container)
    return view


def build_verify_gate_view(guild: discord.Guild, *, lang: str = "vi") -> BaseV2LayoutView:
    from bot.cogs.verify_start import VerifyGateButton

    view = BaseV2LayoutView(timeout=None, lang=lang)
    container: discord.ui.Container = discord.ui.Container(
        accent_color=int(V2Palette.SUCCESS),
    )
    container.add_item(
        discord.ui.TextDisplay(
            f"## 🛡️ {t(lang, 'verify.gate.card_title')}\n"
            f"{t(lang, 'verify.gate.card_desc', server=guild.name)}"
        )
    )
    container.add_item(ComponentV2Factory.separator(visible=True))
    container.add_item(
        discord.ui.ActionRow(
            VerifyGateButton(
                guild.id,
                label=t(lang, "verify.gate.btn_label"),
                emoji="✅",
                style=discord.ButtonStyle.success,
            )
        )
    )
    container.add_item(ComponentV2Factory.footer("Moonys Security • Cổng Xác Minh Tự Động"))
    view.add_item(container)
    return view


class VerifyStartRoleSelect(discord.ui.RoleSelect):
    def __init__(self, lang: str = "vi") -> None:
        super().__init__(
            placeholder="1️⃣ Chọn Role Member chính thức",
            min_values=1,
            max_values=1,
        )
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        from bot.cogs.verify_start import validate_verify_member_role

        assert isinstance(self.view, VerifyStartSetupView)
        role = self.values[0]
        assert interaction.guild is not None
        try:
            validate_verify_member_role(interaction.guild, role)
            self.view.selected_role = role
        except Problem as exc:
            await interaction.response.send_message(
                f"❌ Role không hợp lệ: {exc}",
                ephemeral=True,
            )
            return
        await self.view.refresh_ui(interaction)


class VerifyStartChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, default_ids: list[int] | None = None, lang: str = "vi") -> None:
        super().__init__(
            channel_types=[
                discord.ChannelType.category,
                discord.ChannelType.text,
                discord.ChannelType.voice,
                discord.ChannelType.forum,
                discord.ChannelType.stage_voice,
            ],
            placeholder="2️⃣ Whitelist Danh mục / Kênh miễn trừ (tối đa 25)",
            min_values=0,
            max_values=25,
        )
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, (VerifyStartSetupView, SecurityWhitelistView))
        selected_ids = [ch.id for ch in self.values]
        self.view.exempt_channel_ids = selected_ids
        if isinstance(self.view, SecurityWhitelistView):
            await self.view.handle_update_channels(interaction, selected_ids)
        else:
            await self.view.refresh_ui(interaction)


class VerifyStartSetupView(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        author_id: int,
        guild: discord.Guild,
        *,
        on_confirm: Callable[[discord.Interaction, VerifyStartSetupView], Coroutine[Any, Any, None]] | None = None,
        lang: str = "vi",
        timeout: float = 300.0,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.on_confirm = on_confirm
        self.selected_role: discord.Role | None = None
        self.exempt_channel_ids: list[int] = []
        self.mode: str = "button"
        self.strip_old_roles: bool = False
        self.lock_new_channels: bool = True
        self.rebuild_components()

    def rebuild_components(self) -> None:
        self.clear_items()

        role_display = f"<@&{self.selected_role.id}>" if self.selected_role else "`Chưa chọn`"
        mode_text = "1 chạm (Nút bấm)" if self.mode == "button" else "Captcha (6 ký tự)"
        strip_text = "BẬT" if self.strip_old_roles else "TẮT"
        lock_text = "BẬT" if self.lock_new_channels else "TẮT"
        exempt_count = len(self.exempt_channel_ids)

        container: discord.ui.Container = discord.ui.Container(
            accent_color=int(V2Palette.BRAND)
        )
        container.add_item(
            discord.ui.TextDisplay(
                f"## 🚀 {t(self.lang, 'verify.panel.start_title')}\n"
                f"{t(self.lang, 'verify.panel.start_subtitle')}"
            )
        )
        container.add_item(ComponentV2Factory.separator(visible=True))
        container.add_item(
            discord.ui.TextDisplay(
                f"• **Vai trò Member chính thức:** {role_display}\n"
                f"• **Chế độ xác minh:** `{mode_text}`\n"
                f"• **Kênh/Danh mục miễn trừ:** `{exempt_count}` đã chọn\n"
                f"• **Gỡ role Member cũ khỏi người thật:** `{strip_text}`\n"
                f"• **Tự động khóa kênh mới tạo:** `{lock_text}`"
            )
        )
        container.add_item(ComponentV2Factory.separator(visible=True))

        container.add_item(discord.ui.ActionRow(VerifyStartRoleSelect(lang=self.lang)))
        container.add_item(
            discord.ui.ActionRow(
                VerifyStartChannelSelect(default_ids=self.exempt_channel_ids, lang=self.lang)
            )
        )

        mode_btn: discord.ui.Button = discord.ui.Button(
            label=f"🔐 Chế độ: {'1 chạm' if self.mode == 'button' else 'Captcha'}",
            style=discord.ButtonStyle.secondary,
            custom_id="verify_setup:toggle_mode",
        )
        mode_btn.callback = self.on_toggle_mode  # type: ignore[method-assign]

        strip_btn: discord.ui.Button = discord.ui.Button(
            label=f"🧹 Gỡ Role Member cũ: {strip_text}",
            style=discord.ButtonStyle.primary if self.strip_old_roles else discord.ButtonStyle.secondary,
            custom_id="verify_setup:toggle_strip",
        )
        strip_btn.callback = self.on_toggle_strip  # type: ignore[method-assign]

        lock_btn: discord.ui.Button = discord.ui.Button(
            label=f"🔒 Tự khóa kênh mới: {lock_text}",
            style=discord.ButtonStyle.primary if self.lock_new_channels else discord.ButtonStyle.secondary,
            custom_id="verify_setup:toggle_lock",
        )
        lock_btn.callback = self.on_toggle_lock  # type: ignore[method-assign]

        container.add_item(discord.ui.ActionRow(mode_btn, strip_btn, lock_btn))

        confirm_btn: discord.ui.Button = discord.ui.Button(
            label="🚀 Xác nhận & Kích hoạt",
            style=discord.ButtonStyle.success,
            custom_id="verify_setup:confirm",
        )
        confirm_btn.callback = self.on_confirm_click  # type: ignore[method-assign]

        cancel_btn: discord.ui.Button = discord.ui.Button(
            label="❌ Hủy",
            style=discord.ButtonStyle.danger,
            custom_id="verify_setup:cancel",
        )
        cancel_btn.callback = self.on_cancel_click  # type: ignore[method-assign]

        container.add_item(discord.ui.ActionRow(confirm_btn, cancel_btn))
        container.add_item(ComponentV2Factory.footer("Moonys Verification Gate V2"))
        self.add_item(container)

    async def refresh_ui(self, interaction: discord.Interaction) -> None:
        self.rebuild_components()
        await ComponentV2Factory.edit_v2(interaction, self, action="Cập nhật bảng cài đặt")

    async def on_toggle_mode(self, interaction: discord.Interaction) -> None:
        self.mode = "captcha" if self.mode == "button" else "button"
        await self.refresh_ui(interaction)

    async def on_toggle_strip(self, interaction: discord.Interaction) -> None:
        self.strip_old_roles = not self.strip_old_roles
        await self.refresh_ui(interaction)

    async def on_toggle_lock(self, interaction: discord.Interaction) -> None:
        self.lock_new_channels = not self.lock_new_channels
        await self.refresh_ui(interaction)

    async def on_cancel_click(self, interaction: discord.Interaction) -> None:
        self.stop()
        msg = f"❌ {t(self.lang, 'verify.confirm_cancel')}"
        notice = build_static_v2_notice(msg, accent_color=int(V2Palette.DANGER))
        if interaction.response.is_done():
            await interaction.edit_original_response(view=notice)
        else:
            await interaction.response.edit_message(view=notice)

    async def on_confirm_click(self, interaction: discord.Interaction) -> None:
        if self.selected_role is None:
            await interaction.response.send_message(
                f"❌ {t(self.lang, 'verify.role_required')}",
                ephemeral=True,
            )
            return

        if self.on_confirm is not None:
            await self.on_confirm(interaction, self)


class SecurityWhitelistView(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        author_id: int,
        guild: discord.Guild,
        cfg: GuildConfig,
        *,
        on_repost: Callable[[discord.Interaction], Coroutine[Any, Any, None]] | None = None,
        on_sync_channels: Callable[[discord.Interaction], Coroutine[Any, Any, None]] | None = None,
        on_reset_confirm: Callable[[discord.Interaction], Coroutine[Any, Any, None]] | None = None,
        lang: str = "vi",
        timeout: float = 300.0,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.cfg = cfg
        self.exempt_channel_ids = list(cfg.verify_exempt_channel_ids)
        self.confirming_reset = False
        self.on_repost = on_repost
        self.on_sync_channels = on_sync_channels
        self.on_reset_confirm = on_reset_confirm
        self.rebuild_components()

    def rebuild_components(self) -> None:
        self.clear_items()

        role_display = f"<@&{self.cfg.verify_member_role_id}>" if self.cfg.verify_member_role_id else "`Chưa cấu hình`"
        verify_chan = f"<#{self.cfg.verify_channel_id}>" if self.cfg.verify_channel_id else "`Chưa tạo`"
        mode_text = "1 chạm (Nút bấm)" if self.cfg.verify_mode == "button" else "Captcha (6 ký tự)"
        lock_text = "BẬT" if self.cfg.verify_lock_new_channels else "TẮT"
        exempt_count = len(self.exempt_channel_ids)

        container: discord.ui.Container = discord.ui.Container(
            accent_color=int(V2Palette.BRAND)
        )
        container.add_item(
            discord.ui.TextDisplay(
                f"## 🛡️ {t(self.lang, 'verify.panel.whitelist_title')}\n"
                f"{t(self.lang, 'verify.panel.whitelist_subtitle')}"
            )
        )
        container.add_item(ComponentV2Factory.separator(visible=True))
        container.add_item(
            discord.ui.TextDisplay(
                f"• **Trạng thái cổng:** `🟢 Đang kích hoạt`\n"
                f"• **Vai trò Member:** {role_display}\n"
                f"• **Kênh xác minh:** {verify_chan}\n"
                f"• **Chế độ:** `{mode_text}`\n"
                f"• **Tự khóa kênh mới:** `{lock_text}`\n"
                f"• **Kênh/Danh mục miễn trừ:** `{exempt_count}` kênh"
            )
        )
        container.add_item(ComponentV2Factory.separator(visible=True))

        container.add_item(
            discord.ui.ActionRow(
                VerifyStartChannelSelect(default_ids=self.exempt_channel_ids, lang=self.lang)
            )
        )

        repost_btn: discord.ui.Button = discord.ui.Button(
            label="📩 Đăng lại thẻ xác minh",
            style=discord.ButtonStyle.primary,
            custom_id="verify_wl:repost",
        )
        repost_btn.callback = self.on_repost_click  # type: ignore[method-assign]

        toggle_mode_btn: discord.ui.Button = discord.ui.Button(
            label=f"🔐 Chế độ: {'1 chạm' if self.cfg.verify_mode == 'button' else 'Captcha'}",
            style=discord.ButtonStyle.secondary,
            custom_id="verify_wl:toggle_mode",
        )
        toggle_mode_btn.callback = self.on_toggle_mode_click  # type: ignore[method-assign]

        sync_btn: discord.ui.Button = discord.ui.Button(
            label="🔄 Đồng bộ quyền kênh",
            style=discord.ButtonStyle.secondary,
            custom_id="verify_wl:sync",
        )
        sync_btn.callback = self.on_sync_click  # type: ignore[method-assign]

        container.add_item(discord.ui.ActionRow(repost_btn, toggle_mode_btn, sync_btn))

        if self.confirming_reset:
            reset_confirm_btn: discord.ui.Button = discord.ui.Button(
                label="⚠️ Xác nhận ĐẶT LẠI CỔNG XÁC MINH",
                style=discord.ButtonStyle.danger,
                custom_id="verify_wl:confirm_reset",
            )
            reset_confirm_btn.callback = self.on_reset_confirmed  # type: ignore[method-assign]

            reset_cancel_btn: discord.ui.Button = discord.ui.Button(
                label="Hủy",
                style=discord.ButtonStyle.secondary,
                custom_id="verify_wl:cancel_reset",
            )
            reset_cancel_btn.callback = self.on_cancel_reset  # type: ignore[method-assign]

            container.add_item(discord.ui.ActionRow(reset_confirm_btn, reset_cancel_btn))
        else:
            reset_btn: discord.ui.Button = discord.ui.Button(
                label="⚠️ Đặt lại Cổng Xác Minh",
                style=discord.ButtonStyle.danger,
                custom_id="verify_wl:reset",
            )
            reset_btn.callback = self.on_reset_click  # type: ignore[method-assign]
            container.add_item(discord.ui.ActionRow(reset_btn))

        container.add_item(ComponentV2Factory.footer("Moonys Whitelist Manager V2"))
        self.add_item(container)

    async def handle_update_channels(
        self, interaction: discord.Interaction, selected_ids: list[int]
    ) -> None:
        self.cfg = await self.bot.db.configure(
            self.guild.id, verify_exempt_channel_ids=selected_ids
        )
        self.exempt_channel_ids = list(self.cfg.verify_exempt_channel_ids)
        self.rebuild_components()
        await ComponentV2Factory.edit_v2(
            interaction, self, action="Cập nhật whitelist kênh"
        )

    async def on_repost_click(self, interaction: discord.Interaction) -> None:
        if self.on_repost is not None:
            await self.on_repost(interaction)

    async def on_toggle_mode_click(self, interaction: discord.Interaction) -> None:
        new_mode = "captcha" if self.cfg.verify_mode == "button" else "button"
        self.cfg = await self.bot.db.configure(self.guild.id, verify_mode=new_mode)
        self.rebuild_components()
        await ComponentV2Factory.edit_v2(
            interaction, self, action="Đổi chế độ xác minh"
        )

    async def on_sync_click(self, interaction: discord.Interaction) -> None:
        if self.on_sync_channels is not None:
            await self.on_sync_channels(interaction)

    async def on_reset_click(self, interaction: discord.Interaction) -> None:
        self.confirming_reset = True
        self.rebuild_components()
        await ComponentV2Factory.edit_v2(
            interaction, self, action="Mở xác nhận đặt lại cổng"
        )

    async def on_cancel_reset(self, interaction: discord.Interaction) -> None:
        self.confirming_reset = False
        self.rebuild_components()
        await ComponentV2Factory.edit_v2(
            interaction, self, action="Hủy xác nhận đặt lại cổng"
        )

    async def on_reset_confirmed(self, interaction: discord.Interaction) -> None:
        if self.on_reset_confirm is not None:
            await self.on_reset_confirm(interaction)
